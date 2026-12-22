package main

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"math/big"
	"net"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"fiatjaf.com/nostr"
	bolt "go.etcd.io/bbolt"
)

var pushSubsBucket = []byte("push_subs")

const (
	maxSubsPerPubkey     = 4
	maxPushSubBodyBytes  = 8 * 1024
	defaultPushCooldown  = 12 * time.Second
	defaultPushTimeout   = 6 * time.Second
	maxConcurrentPushes  = 16
	vapidJWTExpiry       = 12 * time.Hour
	pushTTLSections      = "86400"
	pushActionSubscribe  = "push_subscribe"
	pushActionUnsub      = "push_unsubscribe"
)

type vapidKeyFile struct {
	PrivateKey string `json:"private_key"` // 32-byte raw big-endian scalar, base64url no-pad
	PublicKey  string `json:"public_key"`  // 65-byte uncompressed 0x04||X||Y, base64url no-pad
	Subject    string `json:"subject"`
}

type pushSubscriptionKeys struct {
	P256dh string `json:"p256dh"`
	Auth   string `json:"auth"`
}

type pushSubscription struct {
	Endpoint  string               `json:"endpoint"`
	Keys      pushSubscriptionKeys `json:"keys"`
	UpdatedAt int64                `json:"updated_at"`
}

// PushHub stores per-device Web Push subscriptions and dispatches zero-plaintext
// RFC 8292 VAPID wake-up ticks whenever an encrypted NIP-59 gift-wrap lands for
// a subscribed device that does not currently hold a live WebSocket connection.
type PushHub struct {
	db                   *bolt.DB
	privKey              *ecdsa.PrivateKey
	pubKeyB64            string
	subject              string
	allow                *Allowlist
	client               *http.Client
	cooldown             time.Duration
	allowLoopbackForTest bool

	mu        sync.Mutex
	online    map[string]int
	lastPush  map[string]time.Time
	sem       chan struct{}
	inflight  sync.WaitGroup
}

func pad32(b []byte) []byte {
	out := make([]byte, 32)
	if len(b) >= 32 {
		copy(out, b[len(b)-32:])
	} else {
		copy(out[32-len(b):], b)
	}
	return out
}

func encodeUncompressedP256(pub *ecdsa.PublicKey) []byte {
	out := make([]byte, 65)
	out[0] = 0x04
	copy(out[1:33], pad32(pub.X.Bytes()))
	copy(out[33:65], pad32(pub.Y.Bytes()))
	return out
}

func defaultVapidSubject(relayDomain string) string {
	if envSub := strings.TrimSpace(os.Getenv("SYKE_VAPID_SUBJECT")); envSub != "" {
		if strings.HasPrefix(envSub, "mailto:") || strings.HasPrefix(envSub, "https://") {
			return envSub
		}
	}
	host := strings.TrimSpace(relayDomain)
	host = strings.TrimPrefix(host, "https://")
	host = strings.TrimPrefix(host, "http://")
	if idx := strings.IndexByte(host, '/'); idx >= 0 {
		host = host[:idx]
	}
	if h, _, err := net.SplitHostPort(host); err == nil && h != "" {
		host = h
	}
	if host == "" || host == "localhost" || net.ParseIP(host) != nil {
		host = "syke.local"
	}
	return "mailto:syke-push@" + host
}

func loadOrCreateVapidKeys(path string, relayDomain string) (*ecdsa.PrivateKey, string, string, error) {
	if raw, err := os.ReadFile(path); err == nil && len(raw) > 0 {
		var saved vapidKeyFile
		if err := json.Unmarshal(raw, &saved); err == nil && saved.PrivateKey != "" {
			dBytes, err := base64.RawURLEncoding.DecodeString(saved.PrivateKey)
			if err == nil && len(dBytes) == 32 {
				curve := elliptic.P256()
				d := new(big.Int).SetBytes(dBytes)
				if d.Sign() > 0 && d.Cmp(curve.Params().N) < 0 {
					x, y := curve.ScalarBaseMult(dBytes)
					priv := &ecdsa.PrivateKey{
						PublicKey: ecdsa.PublicKey{Curve: curve, X: x, Y: y},
						D:         d,
					}
					pubB64 := base64.RawURLEncoding.EncodeToString(encodeUncompressedP256(&priv.PublicKey))
					sub := saved.Subject
					if sub == "" {
						sub = defaultVapidSubject(relayDomain)
					}
					return priv, pubB64, sub, nil
				}
			}
		}
	}

	priv, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return nil, "", "", fmt.Errorf("generate VAPID key: %w", err)
	}
	dB64 := base64.RawURLEncoding.EncodeToString(pad32(priv.D.Bytes()))
	pubB64 := base64.RawURLEncoding.EncodeToString(encodeUncompressedP256(&priv.PublicKey))
	sub := defaultVapidSubject(relayDomain)
	payload, err := json.MarshalIndent(vapidKeyFile{
		PrivateKey: dB64,
		PublicKey:  pubB64,
		Subject:    sub,
	}, "", "  ")
	if err != nil {
		return nil, "", "", err
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o750); err != nil {
		return nil, "", "", err
	}
	tmp := path + ".tmp"
	if err := os.WriteFile(tmp, payload, 0o600); err != nil {
		return nil, "", "", err
	}
	if err := os.Rename(tmp, path); err != nil {
		_ = os.Remove(tmp)
		return nil, "", "", err
	}
	return priv, pubB64, sub, nil
}

func isDisallowedPushIP(ip net.IP) bool {
	if ip == nil {
		return true
	}
	if ip.IsLoopback() || ip.IsPrivate() || ip.IsLinkLocalUnicast() ||
		ip.IsLinkLocalMulticast() || ip.IsMulticast() || ip.IsUnspecified() {
		return true
	}
	if ip4 := ip.To4(); ip4 != nil {
		// Reject CGNAT 100.64.0.0/10 and cloud metadata 169.254.0.0/16 explicitly.
		if ip4[0] == 100 && ip4[1] >= 64 && ip4[1] <= 127 {
			return true
		}
		if ip4[0] == 169 && ip4[1] == 254 {
			return true
		}
	}
	return false
}

func validatePushEndpoint(raw string, allowLoopback bool) (string, string, error) {
	cleaned := strings.TrimSpace(raw)
	if cleaned == "" || len(cleaned) > 2048 {
		return "", "", errors.New("push endpoint URL is required and must be <= 2048 chars")
	}
	u, err := url.Parse(cleaned)
	if err != nil {
		return "", "", fmt.Errorf("invalid push endpoint URL: %w", err)
	}
	if u.User != nil {
		return "", "", errors.New("push endpoint URL must not contain userinfo")
	}
	host := strings.ToLower(strings.TrimSpace(u.Hostname()))
	if host == "" {
		return "", "", errors.New("push endpoint host is required")
	}
	if allowLoopback && (u.Scheme == "http" || u.Scheme == "https") &&
		(host == "127.0.0.1" || host == "::1" || host == "localhost") {
		aud := u.Scheme + "://" + u.Host
		return cleaned, aud, nil
	}
	if u.Scheme != "https" {
		return "", "", errors.New("push endpoint must use https")
	}
	if port := u.Port(); port != "" && port != "443" {
		return "", "", errors.New("push endpoint must use standard HTTPS port")
	}
	if strings.HasSuffix(host, ".local") || strings.HasSuffix(host, ".internal") || host == "localhost" {
		return "", "", errors.New("push endpoint host is not publicly routable")
	}
	if ip := net.ParseIP(host); ip != nil && isDisallowedPushIP(ip) {
		return "", "", errors.New("push endpoint IP is not publicly routable")
	}
	aud := "https://" + host
	return cleaned, aud, nil
}

func newSafePushHTTPClient(allowLoopback bool) *http.Client {
	dialer := &net.Dialer{Timeout: 4 * time.Second, KeepAlive: 15 * time.Second}
	transport := &http.Transport{
		Proxy:               http.ProxyFromEnvironment,
		MaxIdleConns:        32,
		IdleConnTimeout:     60 * time.Second,
		TLSHandshakeTimeout: 4 * time.Second,
		DialContext: func(ctx context.Context, network, addr string) (net.Conn, error) {
			if allowLoopback {
				return dialer.DialContext(ctx, network, addr)
			}
			host, port, err := net.SplitHostPort(addr)
			if err != nil {
				return nil, err
			}
			ips, err := net.DefaultResolver.LookupIPAddr(ctx, host)
			if err != nil {
				return nil, err
			}
			var allowed []net.IP
			for _, ipAddr := range ips {
				if !isDisallowedPushIP(ipAddr.IP) {
					allowed = append(allowed, ipAddr.IP)
				}
			}
			if len(allowed) == 0 {
				return nil, errors.New("push endpoint resolved only to non-public IPs")
			}
			var lastErr error
			for _, ip := range allowed {
				conn, err := dialer.DialContext(ctx, network, net.JoinHostPort(ip.String(), port))
				if err == nil {
					return conn, nil
				}
				lastErr = err
			}
			return nil, lastErr
		},
	}
	return &http.Client{
		Transport: transport,
		Timeout:   defaultPushTimeout,
		CheckRedirect: func(_ *http.Request, _ []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}
}

func openPushHub(dataDir string, relayDomain string, allow *Allowlist) (*PushHub, error) {
	dbDir := filepath.Join(dataDir, "db")
	if err := os.MkdirAll(dbDir, 0o750); err != nil {
		return nil, err
	}
	priv, pubB64, sub, err := loadOrCreateVapidKeys(filepath.Join(dbDir, "vapid.json"), relayDomain)
	if err != nil {
		return nil, err
	}
	db, err := bolt.Open(filepath.Join(dbDir, "push-subs.bolt"), 0o600, &bolt.Options{Timeout: 5 * time.Second})
	if err != nil {
		return nil, err
	}
	if err := db.Update(func(tx *bolt.Tx) error {
		_, err := tx.CreateBucketIfNotExists(pushSubsBucket)
		return err
	}); err != nil {
		db.Close()
		return nil, err
	}
	return &PushHub{
		db:       db,
		privKey:  priv,
		pubKeyB64: pubB64,
		subject:  sub,
		allow:    allow,
		client:   newSafePushHTTPClient(false),
		cooldown: defaultPushCooldown,
		online:   make(map[string]int),
		lastPush: make(map[string]time.Time),
		sem:      make(chan struct{}, maxConcurrentPushes),
	}, nil
}

func (ph *PushHub) Close() error {
	ph.inflight.Wait()
	if ph.db != nil {
		return ph.db.Close()
	}
	return nil
}

func (ph *PushHub) PublicKey() string {
	return ph.pubKeyB64
}

func (ph *PushHub) MarkOnline(pubkeyHex string) {
	pk := strings.ToLower(strings.TrimSpace(pubkeyHex))
	if pk == "" {
		return
	}
	ph.mu.Lock()
	ph.online[pk]++
	ph.mu.Unlock()
}

func (ph *PushHub) MarkOffline(pubkeyHex string) {
	pk := strings.ToLower(strings.TrimSpace(pubkeyHex))
	if pk == "" {
		return
	}
	ph.mu.Lock()
	if n := ph.online[pk]; n <= 1 {
		delete(ph.online, pk)
	} else {
		ph.online[pk] = n - 1
	}
	ph.mu.Unlock()
}

func (ph *PushHub) IsOnline(pubkeyHex string) bool {
	pk := strings.ToLower(strings.TrimSpace(pubkeyHex))
	ph.mu.Lock()
	defer ph.mu.Unlock()
	return ph.online[pk] > 0
}

func (ph *PushHub) SubscriptionCount() int {
	total := 0
	_ = ph.db.View(func(tx *bolt.Tx) error {
		b := tx.Bucket(pushSubsBucket)
		if b == nil {
			return nil
		}
		return b.ForEach(func(_, v []byte) error {
			var list []pushSubscription
			if json.Unmarshal(v, &list) == nil {
				total += len(list)
			}
			return nil
		})
	})
	return total
}

func (ph *PushHub) UpsertSubscription(pubkeyHex string, sub pushSubscription) error {
	pk := strings.ToLower(strings.TrimSpace(pubkeyHex))
	if len(pk) != 64 {
		return errors.New("invalid pubkey")
	}
	cleanedEndpoint, _, err := validatePushEndpoint(sub.Endpoint, ph.allowLoopbackForTest)
	if err != nil {
		return err
	}
	sub.Endpoint = cleanedEndpoint
	sub.Keys.P256dh = strings.TrimSpace(sub.Keys.P256dh)
	sub.Keys.Auth = strings.TrimSpace(sub.Keys.Auth)
	sub.UpdatedAt = time.Now().Unix()

	return ph.db.Update(func(tx *bolt.Tx) error {
		b := tx.Bucket(pushSubsBucket)
		var existing []pushSubscription
		if raw := b.Get([]byte(pk)); raw != nil {
			_ = json.Unmarshal(raw, &existing)
		}
		updated := make([]pushSubscription, 0, len(existing)+1)
		for _, item := range existing {
			if item.Endpoint != sub.Endpoint {
				updated = append(updated, item)
			}
		}
		updated = append(updated, sub)
		if len(updated) > maxSubsPerPubkey {
			updated = updated[len(updated)-maxSubsPerPubkey:]
		}
		encoded, err := json.Marshal(updated)
		if err != nil {
			return err
		}
		return b.Put([]byte(pk), encoded)
	})
}

func (ph *PushHub) RemoveSubscription(pubkeyHex string, endpoint string) error {
	pk := strings.ToLower(strings.TrimSpace(pubkeyHex))
	cleanEp := strings.TrimSpace(endpoint)
	return ph.db.Update(func(tx *bolt.Tx) error {
		b := tx.Bucket(pushSubsBucket)
		if cleanEp == "" {
			return b.Delete([]byte(pk))
		}
		raw := b.Get([]byte(pk))
		if raw == nil {
			return nil
		}
		var existing []pushSubscription
		if err := json.Unmarshal(raw, &existing); err != nil {
			return b.Delete([]byte(pk))
		}
		kept := make([]pushSubscription, 0, len(existing))
		for _, item := range existing {
			if item.Endpoint != cleanEp {
				kept = append(kept, item)
			}
		}
		if len(kept) == 0 {
			return b.Delete([]byte(pk))
		}
		encoded, err := json.Marshal(kept)
		if err != nil {
			return err
		}
		return b.Put([]byte(pk), encoded)
	})
}

func (ph *PushHub) getSubscriptions(pubkeyHex string) []pushSubscription {
	pk := strings.ToLower(strings.TrimSpace(pubkeyHex))
	var out []pushSubscription
	_ = ph.db.View(func(tx *bolt.Tx) error {
		raw := tx.Bucket(pushSubsBucket).Get([]byte(pk))
		if raw != nil {
			_ = json.Unmarshal(raw, &out)
		}
		return nil
	})
	return out
}

func (ph *PushHub) buildVapidAuthHeader(audience string) (string, error) {
	hdrJSON, _ := json.Marshal(map[string]string{
		"typ": "JWT",
		"alg": "ES256",
	})
	claimsJSON, _ := json.Marshal(map[string]any{
		"aud": audience,
		"exp": time.Now().Add(vapidJWTExpiry).Unix(),
		"sub": ph.subject,
	})
	signingInput := base64.RawURLEncoding.EncodeToString(hdrJSON) + "." +
		base64.RawURLEncoding.EncodeToString(claimsJSON)
	digest := sha256.Sum256([]byte(signingInput))
	r, s, err := ecdsa.Sign(rand.Reader, ph.privKey, digest[:])
	if err != nil {
		return "", err
	}
	sig := make([]byte, 64)
	copy(sig[:32], pad32(r.Bytes()))
	copy(sig[32:], pad32(s.Bytes()))
	jwt := signingInput + "." + base64.RawURLEncoding.EncodeToString(sig)
	return fmt.Sprintf("vapid t=%s, k=%s", jwt, ph.pubKeyB64), nil
}

// NotifyGiftWrap triggers an asynchronous zero-plaintext VAPID push tick to each
// subscribed offline allowlisted recipient tagged via #p on a kind:1059 event
// ONLY when the sender explicitly opted into waking the recipient via an outer
// ["push", "1"] tag. Silent background sync (peer/note, page refreshes,
// streaming deltas, roster updates) omits that tag and never buzzes the phone.
func (ph *PushHub) NotifyGiftWrap(evt nostr.Event) {
	if ph == nil || evt.Kind != 1059 {
		return
	}
	wantsPush := false
	for _, tag := range evt.Tags {
		if len(tag) >= 2 && tag[0] == "push" {
			v := strings.ToLower(strings.TrimSpace(tag[1]))
			if v != "" && v != "0" && v != "false" {
				wantsPush = true
				break
			}
		}
	}
	if !wantsPush {
		return
	}
	seenTargets := make(map[string]struct{})
	for _, tag := range evt.Tags {
		if len(tag) < 2 || tag[0] != "p" {
			continue
		}
		targetHex := strings.ToLower(strings.TrimSpace(tag[1]))
		if len(targetHex) != 64 {
			continue
		}
		if _, dup := seenTargets[targetHex]; dup {
			continue
		}
		seenTargets[targetHex] = struct{}{}
		ph.triggerForPubkey(targetHex)
	}
}

func (ph *PushHub) triggerForPubkey(pubkeyHex string) {
	pk, err := nostr.PubKeyFromHex(pubkeyHex)
	if err != nil {
		return
	}
	if ph.allow != nil && !ph.allow.IsAllowed(pk) {
		_ = ph.RemoveSubscription(pubkeyHex, "")
		return
	}
	subs := ph.getSubscriptions(pubkeyHex)
	if len(subs) == 0 {
		return
	}

	now := time.Now()
	ph.mu.Lock()
	if ph.online[pubkeyHex] > 0 {
		ph.mu.Unlock()
		return
	}
	if last, ok := ph.lastPush[pubkeyHex]; ok && now.Sub(last) < ph.cooldown {
		ph.mu.Unlock()
		return
	}
	ph.lastPush[pubkeyHex] = now
	if len(ph.lastPush) > 1024 {
		for k, ts := range ph.lastPush {
			if now.Sub(ts) > 10*time.Minute {
				delete(ph.lastPush, k)
			}
		}
	}
	ph.mu.Unlock()

	for _, sub := range subs {
		select {
		case ph.sem <- struct{}{}:
			ph.inflight.Add(1)
			go func(targetPK string, s pushSubscription) {
				defer func() {
					<-ph.sem
					ph.inflight.Done()
				}()
				ph.sendTickle(targetPK, s)
			}(pubkeyHex, sub)
		default:
			log.Printf("push: concurrency cap reached; dropping coalesced tickle for %s", pubkeyHex[:12])
			return
		}
	}
}

func (ph *PushHub) sendTickle(pubkeyHex string, sub pushSubscription) {
	endpoint, audience, err := validatePushEndpoint(sub.Endpoint, ph.allowLoopbackForTest)
	if err != nil {
		_ = ph.RemoveSubscription(pubkeyHex, sub.Endpoint)
		return
	}
	authHdr, err := ph.buildVapidAuthHeader(audience)
	if err != nil {
		log.Printf("push: VAPID sign failed: %v", err)
		return
	}
	req, err := http.NewRequest(http.MethodPost, endpoint, nil)
	if err != nil {
		return
	}
	req.Header.Set("Authorization", authHdr)
	req.Header.Set("TTL", pushTTLSections)
	req.Header.Set("Urgency", "normal")
	req.ContentLength = 0

	resp, err := ph.client.Do(req)
	if err != nil {
		log.Printf("push: delivery error for %s: %v", pubkeyHex[:12], err)
		return
	}
	defer resp.Body.Close()
	_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 4096))

	if resp.StatusCode == http.StatusNotFound || resp.StatusCode == http.StatusGone {
		_ = ph.RemoveSubscription(pubkeyHex, sub.Endpoint)
		log.Printf("push: pruned expired subscription (%d) for %s", resp.StatusCode, pubkeyHex[:12])
	} else if resp.StatusCode >= 400 {
		log.Printf("push: service returned %d for %s", resp.StatusCode, pubkeyHex[:12])
	}
}

func setPushCORSHeaders(w http.ResponseWriter) {
	w.Header().Set("Access-Control-Allow-Origin", "*")
	w.Header().Set("Access-Control-Allow-Methods", "GET, PUT, DELETE, OPTIONS")
	w.Header().Set("Access-Control-Allow-Headers", "Authorization, Content-Type")
	w.Header().Set("Access-Control-Max-Age", "3600")
}

func makePushVapidKeyHandler(ph *PushHub) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		setPushCORSHeaders(w)
		if r.Method == http.MethodOptions {
			w.WriteHeader(http.StatusNoContent)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Cache-Control", "public, max-age=300")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"ok":         true,
			"enabled":    true,
			"public_key": ph.PublicKey(),
		})
	}
}

func makePushSubscribeHandler(ph *PushHub, allow *Allowlist) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		setPushCORSHeaders(w)
		if r.Method == http.MethodOptions {
			w.WriteHeader(http.StatusNoContent)
			return
		}
		if r.Method == http.MethodDelete {
			evt, err := verifyNostrHTTPAuth(r, pushActionUnsub, "", "")
			if err != nil || !allow.IsAllowed(evt.PubKey) {
				http.Error(w, "allowlisted authorization required", http.StatusForbidden)
				return
			}
			ep := strings.TrimSpace(r.URL.Query().Get("endpoint"))
			if ep == "" && r.Body != nil {
				raw, _ := io.ReadAll(io.LimitReader(r.Body, maxPushSubBodyBytes))
				var body struct {
					Endpoint string `json:"endpoint"`
				}
				if json.Unmarshal(raw, &body) == nil {
					ep = strings.TrimSpace(body.Endpoint)
				}
			}
			if err := ph.RemoveSubscription(evt.PubKey.Hex(), ep); err != nil {
				http.Error(w, "failed to remove subscription", http.StatusInternalServerError)
				return
			}
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{"ok": true})
			return
		}

		body, err := io.ReadAll(io.LimitReader(r.Body, maxPushSubBodyBytes+1))
		if err != nil {
			http.Error(w, "read failed", http.StatusBadRequest)
			return
		}
		if len(body) > maxPushSubBodyBytes {
			http.Error(w, "subscription payload too large", http.StatusRequestEntityTooLarge)
			return
		}
		sum := sha256.Sum256(body)
		bodyHash := hex.EncodeToString(sum[:])

		evt, err := verifyNostrHTTPAuth(r, pushActionSubscribe, "", bodyHash)
		if err != nil || !allow.IsAllowed(evt.PubKey) {
			http.Error(w, "allowlisted authorization required", http.StatusForbidden)
			return
		}
		var reqSub pushSubscription
		if err := json.Unmarshal(body, &reqSub); err != nil {
			http.Error(w, "invalid subscription JSON", http.StatusBadRequest)
			return
		}
		if err := ph.UpsertSubscription(evt.PubKey.Hex(), reqSub); err != nil {
			http.Error(w, err.Error(), http.StatusBadRequest)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"ok":         true,
			"subscribed": true,
		})
	}
}
