package main

import (
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"io/fs"
	"log/slog"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"path"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
	"unicode"

	"fiatjaf.com/nostr"
	"fiatjaf.com/nostr/eventstore/boltdb"
	"fiatjaf.com/nostr/khatru"
	"fiatjaf.com/nostr/khatru/blossom"
	nipb7blossom "fiatjaf.com/nostr/nipb7/blossom"
	bolt "go.etcd.io/bbolt"
)

const (
	relayVersion       = "0.2.0"
	maxHTTPAuthSkewSec = 300
	maxHTTPAuthTTLSec  = 360
	maxPairRateKeys    = 1024
	pairKeyLimitPerMin = 10
	pairTargetLimitMin = 30
)

type reqMetaKey struct{}

type httpReqMeta struct {
	TTLSeconds int64
	Uploader   string
	AuthXTags  []string
}

func isDisabledBlossomPath(rawPath string) bool {
	p := path.Clean("/" + strings.ToLower(rawPath))
	for _, blocked := range []string{"/mirror", "/list", "/media", "/report"} {
		if p == blocked || strings.HasPrefix(p, blocked+"/") {
			return true
		}
	}
	return false
}

func withRequestMeta(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if isDisabledBlossomPath(r.URL.Path) {
			http.NotFound(w, r)
			return
		}
		meta := &httpReqMeta{}
		if rawTTL := strings.TrimSpace(r.Header.Get("X-Syke-TTL")); rawTTL != "" {
			if parsed, err := strconv.ParseInt(rawTTL, 10, 64); err == nil && parsed > 0 {
				meta.TTLSeconds = parsed
			}
		}
		ctx := context.WithValue(r.Context(), reqMetaKey{}, meta)
		req := r.WithContext(ctx)
		if strings.HasPrefix(r.URL.Path, "/blob/") {
			if r.Method != http.MethodGet && r.Method != http.MethodHead {
				http.NotFound(w, r)
				return
			}
			rest := strings.TrimPrefix(r.URL.Path, "/blob/")
			if !blobPathRe.MatchString(rest) {
				http.NotFound(w, r)
				return
			}
			w.Header().Set("Access-Control-Allow-Origin", "*")
			w.Header().Set("Access-Control-Expose-Headers", "Content-Length, Content-Type, ETag")
			w.Header().Set("Cache-Control", "public, max-age=31536000, immutable")
			w.Header().Set("Content-Disposition", "attachment")
			req = r.Clone(ctx)
			req.URL.Path = "/" + rest
			req.URL.RawPath = ""
		}
		next.ServeHTTP(w, req)
	})
}

func getReqMeta(ctx context.Context) *httpReqMeta {
	if v := ctx.Value(reqMetaKey{}); v != nil {
		if m, ok := v.(*httpReqMeta); ok {
			return m
		}
	}
	return nil
}

var (
	hex64Re    = regexp.MustCompile(`^[0-9a-f]{64}$`)
	blobPathRe = regexp.MustCompile(`^[0-9a-f]{64}(\.[a-z0-9]{1,10})?$`)
	slugRe     = regexp.MustCompile(`^[a-z0-9][a-z0-9-]{1,63}$`)
)

type Config struct {
	ListenAddr            string `json:"listen_addr"`
	RelayDomain           string `json:"relay_domain"`
	DataDir               string `json:"data_dir"`
	PublicDir             string `json:"public_dir"`
	AllowlistPath         string `json:"allowlist_path"`
	MaxBlobBytes          int64  `json:"max_blob_bytes"`
	MaxTotalBlobBytes     int64  `json:"max_total_blob_bytes"`
	DefaultBlobTTLSeconds int64  `json:"default_blob_ttl_seconds"`
	MaxEventContentBytes  int    `json:"max_event_content_bytes"`
	EventRetentionDays    int    `json:"event_retention_days"`
	// OwnerPubkeys are bootstrap owners merged into the allowlist on every load, so a
	// container needs only SYKE_OWNER_PUBKEYS and no allowlist.json.
	OwnerPubkeys []string `json:"owner_pubkeys"`
}

const placeholderRelayDomain = "relay.example.com"

func defaultConfig() Config {
	return Config{
		ListenAddr:            "127.0.0.1:3334",
		RelayDomain:           placeholderRelayDomain,
		DataDir:               "/var/lib/syke-relay",
		PublicDir:             "/var/www/syke-public",
		AllowlistPath:         "/etc/syke-relay/allowlist.json",
		MaxBlobBytes:          25 * 1024 * 1024,
		MaxTotalBlobBytes:     15 * 1024 * 1024 * 1024,
		DefaultBlobTTLSeconds: 30 * 24 * 3600,
		MaxEventContentBytes:  128 * 1024,
		EventRetentionDays:    30,
	}
}

func loadConfig(path string) (Config, error) {
	cfg := defaultConfig()
	if path == "" {
		return cfg, nil
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		return cfg, fmt.Errorf("read config %s: %w", path, err)
	}
	if err := json.Unmarshal(raw, &cfg); err != nil {
		return cfg, fmt.Errorf("parse config %s: %w", path, err)
	}
	return cfg, nil
}

// resolveConfig reads the JSON config, then applies environment overrides on top.
// A missing file is fine unless the operator passed --config explicitly, so a container
// can run from environment variables alone.
func resolveConfig(path string, explicit bool, getenv func(string) string) (Config, error) {
	cfg := defaultConfig()
	if path != "" {
		loaded, err := loadConfig(path)
		switch {
		case err == nil:
			cfg = loaded
		case explicit || !errors.Is(err, fs.ErrNotExist):
			return cfg, err
		}
	}
	if err := applyEnvOverrides(&cfg, getenv); err != nil {
		return cfg, err
	}
	owners, err := normalizeOwnerPubkeys(cfg.OwnerPubkeys)
	if err != nil {
		return cfg, err
	}
	cfg.OwnerPubkeys = owners
	cfg.RelayDomain = normalizeRelayDomain(cfg.RelayDomain)
	return cfg, nil
}

func applyEnvOverrides(cfg *Config, getenv func(string) string) error {
	env := func(key string) string { return strings.TrimSpace(getenv(key)) }
	if dir := env("SYKE_DATA_DIR"); dir != "" {
		cfg.DataDir = dir
		cfg.PublicDir = filepath.Join(dir, "public")
		cfg.AllowlistPath = filepath.Join(dir, "allowlist.json")
	}
	if listen := env("SYKE_RELAY_LISTEN"); listen != "" {
		cfg.ListenAddr = listen
	} else if port := env("PORT"); port != "" {
		n, err := strconv.Atoi(port)
		if err != nil || n < 1 || n > 65535 {
			return fmt.Errorf("PORT=%q is not a valid TCP port", port)
		}
		cfg.ListenAddr = net.JoinHostPort("0.0.0.0", port)
	}
	if domain := env("SYKE_RELAY_DOMAIN"); domain != "" {
		cfg.RelayDomain = domain
	}
	if raw := env("SYKE_OWNER_PUBKEYS"); raw != "" {
		extra := strings.FieldsFunc(raw, func(r rune) bool { return r == ',' || unicode.IsSpace(r) })
		cfg.OwnerPubkeys = append(cfg.OwnerPubkeys, extra...)
	}
	return nil
}

func normalizeOwnerPubkeys(raw []string) ([]string, error) {
	seen := make(map[string]struct{}, len(raw))
	out := make([]string, 0, len(raw))
	for _, pk := range raw {
		n := strings.ToLower(strings.TrimSpace(pk))
		if n == "" {
			continue
		}
		if !hex64Re.MatchString(n) {
			return nil, fmt.Errorf(
				"owner pubkey %q is not 64-char hex; copy it from `syke setup relay id` on your main machine",
				pk,
			)
		}
		if _, dup := seen[n]; !dup {
			seen[n] = struct{}{}
			out = append(out, n)
		}
	}
	return out, nil
}

// normalizeRelayDomain accepts a pasted URL ("https://relay.example.com/") and keeps the host,
// because the NIP-42 AUTH service URL is built from it.
func normalizeRelayDomain(raw string) string {
	d := strings.TrimSpace(raw)
	for _, scheme := range []string{"https://", "http://", "wss://", "ws://"} {
		if strings.HasPrefix(d, scheme) {
			d = strings.TrimPrefix(d, scheme)
			break
		}
	}
	return strings.TrimRight(d, "/")
}

func startupWarnings(cfg Config, ownerCount int) []string {
	var warnings []string
	if ownerCount == 0 {
		warnings = append(warnings,
			"NO OWNER PUBKEYS CONFIGURED: this relay rejects every write, upload, and pairing. "+
				"Run `syke setup relay id` on your main machine, set SYKE_OWNER_PUBKEYS=<hex> "+
				"(or add it to allowlist.json), and restart the relay.")
	}
	if cfg.RelayDomain == placeholderRelayDomain {
		warnings = append(warnings,
			"SYKE_RELAY_DOMAIN is not set: NIP-42 AUTH expects wss://"+placeholderRelayDomain+
				", so clients cannot authenticate. Set SYKE_RELAY_DOMAIN to your relay's public hostname.")
	}
	return warnings
}

// --- Allowlist ---

type allowlistFile struct {
	OwnerPubkeys   []string `json:"owner_pubkeys"`
	AllowedPubkeys []string `json:"allowed_pubkeys"`
}

type dynamicAllowlistState struct {
	UpdatedAt int64    `json:"updated_at"`
	Pubkeys   []string `json:"pubkeys"`
}

type Allowlist struct {
	mu               sync.RWMutex
	staticPath       string
	dynamicPath      string
	bootstrapOwners  []string
	owners           map[string]struct{}
	allowed          map[string]struct{}
	dynamic          map[string]struct{}
	hasDynamic       bool
	dynamicUpdatedAt int64
	pairHits         map[string][]time.Time
}

func newAllowlist(staticPath, dynamicPath string, bootstrapOwners []string) (*Allowlist, error) {
	al := &Allowlist{
		staticPath:      staticPath,
		dynamicPath:     dynamicPath,
		bootstrapOwners: bootstrapOwners,
		owners:          make(map[string]struct{}),
		allowed:         make(map[string]struct{}),
		dynamic:         make(map[string]struct{}),
		pairHits:        make(map[string][]time.Time),
	}
	if err := al.Reload(); err != nil {
		return nil, err
	}
	return al, nil
}

func (a *Allowlist) Reload() error {
	a.mu.Lock()
	defer a.mu.Unlock()

	owners := make(map[string]struct{})
	allowed := make(map[string]struct{})
	for _, pk := range a.bootstrapOwners {
		owners[pk] = struct{}{}
		allowed[pk] = struct{}{}
	}
	if raw, err := os.ReadFile(a.staticPath); err == nil {
		var f allowlistFile
		if err := json.Unmarshal(raw, &f); err != nil {
			return fmt.Errorf("parse allowlist %s: %w", a.staticPath, err)
		}
		for _, pk := range f.OwnerPubkeys {
			n := strings.ToLower(strings.TrimSpace(pk))
			if hex64Re.MatchString(n) {
				owners[n] = struct{}{}
				allowed[n] = struct{}{}
			}
		}
		for _, pk := range f.AllowedPubkeys {
			n := strings.ToLower(strings.TrimSpace(pk))
			if hex64Re.MatchString(n) {
				allowed[n] = struct{}{}
			}
		}
	}

	dynamic := make(map[string]struct{})
	hasDynamic := false
	var dynamicUpdatedAt int64
	if raw, err := os.ReadFile(a.dynamicPath); err == nil {
		var state dynamicAllowlistState
		if json.Unmarshal(raw, &state) == nil && (state.UpdatedAt > 0 || state.Pubkeys != nil) {
			hasDynamic = true
			dynamicUpdatedAt = state.UpdatedAt
			for _, pk := range state.Pubkeys {
				n := strings.ToLower(strings.TrimSpace(pk))
				if hex64Re.MatchString(n) {
					dynamic[n] = struct{}{}
				}
			}
		} else {
			// Legacy []string format compatibility
			var pks []string
			if json.Unmarshal(raw, &pks) == nil {
				hasDynamic = true
				for _, pk := range pks {
					n := strings.ToLower(strings.TrimSpace(pk))
					if hex64Re.MatchString(n) {
						dynamic[n] = struct{}{}
					}
				}
			}
		}
	}

	a.owners = owners
	a.allowed = allowed
	a.dynamic = dynamic
	a.hasDynamic = hasDynamic
	a.dynamicUpdatedAt = dynamicUpdatedAt
	return nil
}

func (a *Allowlist) IsOwner(pk nostr.PubKey) bool {
	a.mu.RLock()
	defer a.mu.RUnlock()
	_, ok := a.owners[pk.Hex()]
	return ok
}

func (a *Allowlist) IsAllowed(pk nostr.PubKey) bool {
	hexPk := pk.Hex()
	a.mu.RLock()
	defer a.mu.RUnlock()
	if _, ok := a.owners[hexPk]; ok {
		return true
	}
	if a.hasDynamic {
		_, ok := a.dynamic[hexPk]
		return ok
	}
	_, ok := a.allowed[hexPk]
	return ok
}

func (a *Allowlist) HasAllowedTargetTag(evt nostr.Event) bool {
	a.mu.RLock()
	defer a.mu.RUnlock()
	for _, tag := range evt.Tags {
		if len(tag) >= 2 && tag[0] == "p" {
			target := strings.ToLower(strings.TrimSpace(tag[1]))
			if _, ok := a.owners[target]; ok {
				return true
			}
			if a.hasDynamic {
				if _, ok := a.dynamic[target]; ok {
					return true
				}
			} else {
				if _, ok := a.allowed[target]; ok {
					return true
				}
			}
		}
	}
	return false
}

func (a *Allowlist) PairingRateOK(key string) bool {
	return a.rateCheck(key, pairKeyLimitPerMin)
}

func (a *Allowlist) PairingTargetRateOK(evt nostr.Event) bool {
	for _, tag := range evt.Tags {
		if len(tag) >= 2 && tag[0] == "p" {
			target := strings.ToLower(strings.TrimSpace(tag[1]))
			if hex64Re.MatchString(target) {
				if !a.rateCheck("target:"+target, pairTargetLimitMin) {
					return false
				}
			}
		}
	}
	return true
}

func (a *Allowlist) rateCheck(key string, limit int) bool {
	now := time.Now()
	cutoff := now.Add(-time.Minute)
	a.mu.Lock()
	defer a.mu.Unlock()

	if _, exists := a.pairHits[key]; !exists && len(a.pairHits) >= maxPairRateKeys {
		// Sweep stale entries to prevent unbounded memory growth under throwaway key floods.
		for k, timestamps := range a.pairHits {
			kept := timestamps[:0]
			for _, ts := range timestamps {
				if ts.After(cutoff) {
					kept = append(kept, ts)
				}
			}
			if len(kept) == 0 {
				delete(a.pairHits, k)
			} else {
				a.pairHits[k] = kept
			}
		}
		if len(a.pairHits) >= maxPairRateKeys {
			return false
		}
	}

	prev := a.pairHits[key]
	kept := prev[:0]
	for _, ts := range prev {
		if ts.After(cutoff) {
			kept = append(kept, ts)
		}
	}
	if len(kept) >= limit {
		a.pairHits[key] = kept
		return false
	}
	a.pairHits[key] = append(kept, now)
	return true
}

func (a *Allowlist) PairRateMapSize() int {
	a.mu.RLock()
	defer a.mu.RUnlock()
	return len(a.pairHits)
}

func (a *Allowlist) ApplyOwnerListUpdate(evt nostr.Event) (bool, string) {
	if evt.Kind != 30000 {
		return false, "not kind 30000"
	}
	hasD := false
	for _, tag := range evt.Tags {
		if len(tag) >= 2 && tag[0] == "d" && tag[1] == "syke-allowlist" {
			hasD = true
			break
		}
	}
	if !hasD {
		return false, ""
	}
	if !a.IsOwner(evt.PubKey) {
		return false, "restricted: allowlist update must be signed by an owner key"
	}
	evtTS := int64(evt.CreatedAt)

	next := make(map[string]struct{})
	slice := make([]string, 0)
	for _, tag := range evt.Tags {
		if len(tag) >= 2 && tag[0] == "p" {
			pk := strings.ToLower(strings.TrimSpace(tag[1]))
			if hex64Re.MatchString(pk) {
				if _, dup := next[pk]; !dup {
					next[pk] = struct{}{}
					slice = append(slice, pk)
				}
			}
		}
	}

	a.mu.Lock()
	if a.hasDynamic && evtTS < a.dynamicUpdatedAt {
		a.mu.Unlock()
		return false, "invalid: stale allowlist event (created_at older than current state)"
	}
	a.dynamic = next
	a.hasDynamic = true
	a.dynamicUpdatedAt = evtTS
	a.mu.Unlock()

	if a.dynamicPath != "" {
		payload := dynamicAllowlistState{
			UpdatedAt: evtTS,
			Pubkeys:   slice,
		}
		if raw, err := json.MarshalIndent(payload, "", "  "); err == nil {
			dir := filepath.Dir(a.dynamicPath)
			_ = os.MkdirAll(dir, 0o750)
			if f, err := os.CreateTemp(dir, "allowlist-*.tmp"); err == nil {
				tmpPath := f.Name()
				_, wErr := f.Write(raw)
				cErr := f.Close()
				if wErr == nil && cErr == nil {
					_ = os.Chmod(tmpPath, 0o640)
					_ = os.Rename(tmpPath, a.dynamicPath)
				} else {
					_ = os.Remove(tmpPath)
				}
			}
		}
	}
	return true, ""
}

func (a *Allowlist) Counts() (owners int, total int) {
	a.mu.RLock()
	defer a.mu.RUnlock()
	merged := make(map[string]struct{}, len(a.owners)+len(a.dynamic)+len(a.allowed))
	for k := range a.owners {
		merged[k] = struct{}{}
	}
	if a.hasDynamic {
		for k := range a.dynamic {
			merged[k] = struct{}{}
		}
	} else {
		for k := range a.allowed {
			merged[k] = struct{}{}
		}
	}
	return len(a.owners), len(merged)
}

// --- Blob Store ---

var blobMetaBucket = []byte("blobs")

type blobMeta struct {
	SHA256    string `json:"sha256"`
	Size      int64  `json:"size"`
	CreatedAt int64  `json:"created_at"`
	ExpiresAt int64  `json:"expires_at"`
	Uploader  string `json:"uploader,omitempty"`
}

type BlobStore struct {
	blobsDir   string
	tmpDir     string
	metaDB     *bolt.DB
	maxBytes   int64
	maxTotal   int64
	defaultTTL int64

	mu         sync.RWMutex
	totalBytes int64
	blobCount  int
}

func openBlobStore(dataDir string, maxBytes, maxTotal, defaultTTL int64) (*BlobStore, error) {
	blobsDir := filepath.Join(dataDir, "blobs")
	tmpDir := filepath.Join(dataDir, "tmp")
	dbDir := filepath.Join(dataDir, "db")
	for _, d := range []string{blobsDir, tmpDir, dbDir} {
		if err := os.MkdirAll(d, 0o750); err != nil {
			return nil, err
		}
	}
	metaDB, err := bolt.Open(filepath.Join(dbDir, "meta.bolt"), 0o600, &bolt.Options{Timeout: 2 * time.Second})
	if err != nil {
		return nil, err
	}
	if err := metaDB.Update(func(tx *bolt.Tx) error {
		_, err := tx.CreateBucketIfNotExists(blobMetaBucket)
		return err
	}); err != nil {
		metaDB.Close()
		return nil, err
	}

	bs := &BlobStore{
		blobsDir:   blobsDir,
		tmpDir:     tmpDir,
		metaDB:     metaDB,
		maxBytes:   maxBytes,
		maxTotal:   maxTotal,
		defaultTTL: defaultTTL,
	}
	bs.recomputeTotals()
	return bs, nil
}

func (bs *BlobStore) Close() error {
	return bs.metaDB.Close()
}

func (bs *BlobStore) blobPath(hash string) (string, error) {
	h := strings.ToLower(strings.TrimSpace(hash))
	if !hex64Re.MatchString(h) {
		return "", fmt.Errorf("invalid sha256")
	}
	return filepath.Join(bs.blobsDir, h[:2], h), nil
}

func (bs *BlobStore) recomputeTotals() {
	var total int64
	var count int
	_ = bs.metaDB.View(func(tx *bolt.Tx) error {
		b := tx.Bucket(blobMetaBucket)
		return b.ForEach(func(_, v []byte) error {
			var m blobMeta
			if json.Unmarshal(v, &m) == nil {
				total += m.Size
				count++
			}
			return nil
		})
	})
	bs.mu.Lock()
	bs.totalBytes = total
	bs.blobCount = count
	bs.mu.Unlock()
}

func (bs *BlobStore) WouldExceedHardCap(size int64) bool {
	bs.mu.RLock()
	defer bs.mu.RUnlock()
	return bs.totalBytes+size > bs.maxTotal
}

func (bs *BlobStore) PutAtomic(hash string, body []byte, ttlSeconds int64, uploader string) error {
	h := strings.ToLower(strings.TrimSpace(hash))
	sum := sha256.Sum256(body)
	if hex.EncodeToString(sum[:]) != h {
		return fmt.Errorf("sha256 mismatch")
	}
	dst, err := bs.blobPath(h)
	if err != nil {
		return err
	}
	if err := os.MkdirAll(filepath.Dir(dst), 0o750); err != nil {
		return err
	}
	tmp, err := os.CreateTemp(bs.tmpDir, "upload-*")
	if err != nil {
		return err
	}
	tmpPath := tmp.Name()
	if _, err := tmp.Write(body); err != nil {
		tmp.Close()
		_ = os.Remove(tmpPath)
		return err
	}
	if err := tmp.Sync(); err != nil {
		tmp.Close()
		_ = os.Remove(tmpPath)
		return err
	}
	if err := tmp.Close(); err != nil {
		_ = os.Remove(tmpPath)
		return err
	}
	if err := os.Rename(tmpPath, dst); err != nil {
		_ = os.Remove(tmpPath)
		return err
	}

	if ttlSeconds < 3600 {
		ttlSeconds = bs.defaultTTL
	}
	if ttlSeconds > 90*24*3600 {
		ttlSeconds = 90 * 24 * 3600
	}
	now := time.Now().Unix()
	meta := blobMeta{
		SHA256:    h,
		Size:      int64(len(body)),
		CreatedAt: now,
		ExpiresAt: now + ttlSeconds,
		Uploader:  strings.ToLower(strings.TrimSpace(uploader)),
	}
	raw, _ := json.Marshal(meta)
	if err := bs.metaDB.Update(func(tx *bolt.Tx) error {
		return tx.Bucket(blobMetaBucket).Put([]byte(h), raw)
	}); err != nil {
		return err
	}
	bs.recomputeTotals()
	return nil
}

func (bs *BlobStore) GetMeta(hash string) (*blobMeta, bool) {
	h := strings.ToLower(strings.TrimSpace(hash))
	var out blobMeta
	found := false
	_ = bs.metaDB.View(func(tx *bolt.Tx) error {
		v := tx.Bucket(blobMetaBucket).Get([]byte(h))
		if v != nil && json.Unmarshal(v, &out) == nil {
			found = true
		}
		return nil
	})
	if !found {
		return nil, false
	}
	return &out, true
}

func (bs *BlobStore) Open(hash string) (io.ReadSeeker, error) {
	p, err := bs.blobPath(hash)
	if err != nil {
		return nil, err
	}
	return os.Open(p)
}

func (bs *BlobStore) Delete(hash string) error {
	h := strings.ToLower(strings.TrimSpace(hash))
	p, err := bs.blobPath(h)
	if err != nil {
		return err
	}
	_ = os.Remove(p)
	_ = bs.metaDB.Update(func(tx *bolt.Tx) error {
		return tx.Bucket(blobMetaBucket).Delete([]byte(h))
	})
	bs.recomputeTotals()
	return nil
}

func (bs *BlobStore) RunGCOnce() int {
	now := time.Now().Unix()
	// 1. Clean stale tmp uploads (> 1h)
	if entries, err := os.ReadDir(bs.tmpDir); err == nil {
		for _, e := range entries {
			if info, err := e.Info(); err == nil && time.Since(info.ModTime()) > time.Hour {
				_ = os.Remove(filepath.Join(bs.tmpDir, e.Name()))
			}
		}
	}

	var all []blobMeta
	_ = bs.metaDB.View(func(tx *bolt.Tx) error {
		return tx.Bucket(blobMetaBucket).ForEach(func(_, v []byte) error {
			var m blobMeta
			if json.Unmarshal(v, &m) == nil {
				all = append(all, m)
			}
			return nil
		})
	})

	removed := 0
	var remaining []blobMeta
	var total int64
	for _, m := range all {
		if m.ExpiresAt > 0 && now > m.ExpiresAt {
			_ = bs.Delete(m.SHA256)
			removed++
		} else {
			remaining = append(remaining, m)
			total += m.Size
		}
	}

	// 2. Evict earliest-expiring blobs if above 90% hard cap down to 80%
	highWater := (bs.maxTotal * 9) / 10
	lowWater := (bs.maxTotal * 8) / 10
	if total > highWater {
		sort.Slice(remaining, func(i, j int) bool {
			return remaining[i].ExpiresAt < remaining[j].ExpiresAt
		})
		for _, m := range remaining {
			if total <= lowWater {
				break
			}
			_ = bs.Delete(m.SHA256)
			total -= m.Size
			removed++
		}
	}
	return removed
}

func (bs *BlobStore) Stats() (count int, bytesUsed int64) {
	bs.mu.RLock()
	defer bs.mu.RUnlock()
	return bs.blobCount, bs.totalBytes
}

// --- Public Static Snapshot Publisher (owner-only Nostr kind:24242 auth) ---

func validateAuthEventWindowAndAction(
	evt *nostr.Event,
	expectedAction string,
	expectedSlug string,
	expectedSHA string,
) error {
	if evt == nil {
		return fmt.Errorf("missing auth event")
	}
	if evt.Kind != 24242 {
		return fmt.Errorf("expected kind 24242 auth event")
	}
	if !evt.CheckID() || !evt.VerifySignature() {
		return fmt.Errorf("invalid schnorr signature")
	}
	now := time.Now().Unix()
	diff := now - int64(evt.CreatedAt)
	if diff < -maxHTTPAuthSkewSec || diff > maxHTTPAuthSkewSec {
		return fmt.Errorf("auth event timestamp outside allowed window")
	}

	expTag := evt.Tags.Find("expiration")
	if expTag == nil || len(expTag) < 2 {
		return fmt.Errorf("missing expiration tag on auth event")
	}
	expTS, err := strconv.ParseInt(expTag[1], 10, 64)
	if err != nil {
		return fmt.Errorf("invalid expiration tag on auth event")
	}
	if expTS < now {
		return fmt.Errorf("auth event expired")
	}
	if expTS-now > maxHTTPAuthTTLSec {
		return fmt.Errorf("auth event expiration exceeds 5m cap")
	}

	if expectedAction != "" {
		if evt.Tags.FindWithValue("t", expectedAction) == nil {
			return fmt.Errorf("auth event missing required action tag t=%s", expectedAction)
		}
	}
	if expectedSlug != "" {
		if evt.Tags.FindWithValue("slug", expectedSlug) == nil {
			return fmt.Errorf("auth event missing required slug tag")
		}
	}
	if expectedSHA != "" {
		if evt.Tags.FindWithValue("x", strings.ToLower(expectedSHA)) == nil {
			return fmt.Errorf("auth event missing required x hash tag")
		}
	}
	return nil
}

func verifyNostrHTTPAuth(
	r *http.Request,
	expectedAction string,
	expectedSlug string,
	expectedSHA string,
) (*nostr.Event, error) {
	authHdr := strings.TrimSpace(r.Header.Get("Authorization"))
	if !strings.HasPrefix(authHdr, "Nostr ") {
		return nil, fmt.Errorf("missing Nostr authorization header")
	}
	b64 := strings.TrimSpace(strings.TrimPrefix(authHdr, "Nostr "))
	raw, err := base64.StdEncoding.DecodeString(b64)
	if err != nil {
		raw, err = base64.RawURLEncoding.DecodeString(strings.TrimRight(b64, "="))
		if err != nil {
			return nil, fmt.Errorf("invalid base64 auth event")
		}
	}
	var evt nostr.Event
	if err := json.Unmarshal(raw, &evt); err != nil {
		return nil, fmt.Errorf("invalid auth JSON")
	}
	if err := validateAuthEventWindowAndAction(&evt, expectedAction, expectedSlug, expectedSHA); err != nil {
		return nil, err
	}
	return &evt, nil
}

func makePublicPublishHandler(publicDir string, allow *Allowlist) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		slug := r.PathValue("slug")
		if !slugRe.MatchString(slug) {
			http.Error(w, "invalid slug", http.StatusBadRequest)
			return
		}
		body, err := io.ReadAll(io.LimitReader(r.Body, 10*1024*1024+1))
		if err != nil {
			http.Error(w, "read failed", http.StatusBadRequest)
			return
		}
		if len(body) > 10*1024*1024 {
			http.Error(w, "public snapshot exceeds 10 MiB cap", http.StatusRequestEntityTooLarge)
			return
		}
		sum := sha256.Sum256(body)
		bodyHash := hex.EncodeToString(sum[:])

		evt, err := verifyNostrHTTPAuth(r, "public", slug, bodyHash)
		if err != nil || !allow.IsOwner(evt.PubKey) {
			http.Error(w, "owner authorization required", http.StatusForbidden)
			return
		}
		targetDir := filepath.Join(publicDir, slug)
		if err := os.MkdirAll(targetDir, 0o750); err != nil {
			http.Error(w, "storage error", http.StatusInternalServerError)
			return
		}
		targetFile := filepath.Join(targetDir, "index.html")
		tmpFile, err := os.CreateTemp(targetDir, "index-*.tmp")
		if err != nil {
			http.Error(w, "write error", http.StatusInternalServerError)
			return
		}
		tmp := tmpFile.Name()
		if _, err := tmpFile.Write(body); err != nil {
			tmpFile.Close()
			_ = os.Remove(tmp)
			http.Error(w, "write error", http.StatusInternalServerError)
			return
		}
		if err := tmpFile.Close(); err != nil {
			_ = os.Remove(tmp)
			http.Error(w, "write error", http.StatusInternalServerError)
			return
		}
		_ = os.Chmod(tmp, 0o644)
		if err := os.Rename(tmp, targetFile); err != nil {
			_ = os.Remove(tmp)
			http.Error(w, "rename error", http.StatusInternalServerError)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"ok":    true,
			"slug":  slug,
			"bytes": len(body),
		})
	}
}

func makePublicDeleteHandler(publicDir string, allow *Allowlist) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		slug := r.PathValue("slug")
		if !slugRe.MatchString(slug) {
			http.Error(w, "invalid slug", http.StatusBadRequest)
			return
		}
		evt, err := verifyNostrHTTPAuth(r, "public_delete", slug, "")
		if err != nil || !allow.IsOwner(evt.PubKey) {
			http.Error(w, "owner authorization required", http.StatusForbidden)
			return
		}
		_ = os.RemoveAll(filepath.Join(publicDir, slug))
		w.WriteHeader(http.StatusNoContent)
	}
}

// publicPageCSP gives each page an opaque origin (sandbox without allow-same-origin) and no
// network access, because single-domain installs serve public pages from the relay's own origin.
const publicPageCSP = "sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox; " +
	"default-src 'none'; script-src 'unsafe-inline' 'wasm-unsafe-eval'; style-src 'unsafe-inline'; " +
	"img-src data: blob:; font-src data:; media-src data: blob:; connect-src 'none'; " +
	"frame-ancestors 'none'; base-uri 'none'; form-action 'none'"

func makePublicServeHandler(publicDir string) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		h := w.Header()
		h.Set("X-Content-Type-Options", "nosniff")
		h.Set("Referrer-Policy", "no-referrer")
		slug := r.PathValue("slug")
		if !slugRe.MatchString(slug) {
			http.NotFound(w, r)
			return
		}
		pagePath := filepath.Join(publicDir, slug, "index.html")
		info, err := os.Lstat(pagePath)
		if err != nil || !info.Mode().IsRegular() {
			http.NotFound(w, r)
			return
		}
		f, err := os.Open(pagePath)
		if err != nil {
			http.NotFound(w, r)
			return
		}
		defer f.Close()
		h.Set("Content-Type", "text/html; charset=utf-8")
		h.Set("Content-Security-Policy", publicPageCSP)
		h.Set("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
		h.Set("X-Robots-Tag", "noindex, nofollow")
		h.Set("Cache-Control", "public, max-age=300, stale-while-revalidate=86400")
		http.ServeContent(w, r, "index.html", info.ModTime(), f)
	}
}

// safeBlobIndex wraps khatru's EventStoreBlobIndexWrapper so Keep and Delete always
// finish iterating QueryEvents (releasing bbolt's read tx) before calling SaveEvent/DeleteEvent.
type safeBlobIndex struct {
	blossom.EventStoreBlobIndexWrapper
}

func (s safeBlobIndex) Keep(ctx context.Context, blob nipb7blossom.BlobDescriptor, pubkey nostr.PubKey) error {
	exists := false
	for range s.Store.QueryEvents(nostr.Filter{
		Authors: []nostr.PubKey{pubkey},
		Kinds:   []nostr.Kind{24242},
		Tags:    nostr.TagMap{"x": []string{blob.SHA256}},
	}, 1) {
		exists = true
		break
	}
	if !exists {
		evt := nostr.Event{
			PubKey: pubkey,
			Kind:   24242,
			Tags: nostr.Tags{
				{"x", blob.SHA256},
				{"type", blob.Type},
				{"size", strconv.Itoa(blob.Size)},
			},
			CreatedAt: blob.Uploaded,
		}
		evt.ID = evt.GetID()
		return s.Store.SaveEvent(evt)
	}
	return nil
}

func (s safeBlobIndex) Delete(ctx context.Context, sha256 string, pubkey nostr.PubKey) error {
	var ids []nostr.ID
	for evt := range s.Store.QueryEvents(nostr.Filter{
		Authors: []nostr.PubKey{pubkey},
		Tags:    nostr.TagMap{"x": []string{sha256}},
		Kinds:   []nostr.Kind{24242},
		Limit:   10,
	}, 10) {
		ids = append(ids, evt.ID)
	}
	for _, id := range ids {
		if err := s.Store.DeleteEvent(id); err != nil {
			return err
		}
	}
	return nil
}

// --- Server Wiring ---

func isOwnerProtectedControlEvent(evt nostr.Event) bool {
	if evt.Kind == 30000 {
		for _, tag := range evt.Tags {
			if len(tag) >= 2 && tag[0] == "d" && tag[1] == "syke-allowlist" {
				return true
			}
		}
	}
	if evt.Kind == 30078 {
		for _, tag := range evt.Tags {
			if len(tag) >= 2 && tag[0] == "d" {
				if tag[1] == "syke-roster" || strings.HasPrefix(tag[1], "syke-revocation") {
					return true
				}
			}
		}
	}
	return false
}

func buildServer(cfg Config) (http.Handler, *boltdb.BoltBackend, *BlobStore, *Allowlist, func(), error) {
	if err := os.MkdirAll(filepath.Join(cfg.DataDir, "db"), 0o750); err != nil {
		return nil, nil, nil, nil, nil, err
	}
	allow, err := newAllowlist(
		cfg.AllowlistPath,
		filepath.Join(cfg.DataDir, "db", "allowlist-state.json"),
		cfg.OwnerPubkeys,
	)
	if err != nil {
		return nil, nil, nil, nil, nil, err
	}
	blobs, err := openBlobStore(cfg.DataDir, cfg.MaxBlobBytes, cfg.MaxTotalBlobBytes, cfg.DefaultBlobTTLSeconds)
	if err != nil {
		return nil, nil, nil, nil, nil, err
	}

	evDB := &boltdb.BoltBackend{Path: filepath.Join(cfg.DataDir, "db", "events.bolt")}
	if err := evDB.Init(); err != nil {
		blobs.Close()
		return nil, nil, nil, nil, nil, err
	}
	blIdxDB := &boltdb.BoltBackend{Path: filepath.Join(cfg.DataDir, "db", "blossom-index.bolt")}
	if err := blIdxDB.Init(); err != nil {
		evDB.Close()
		blobs.Close()
		return nil, nil, nil, nil, nil, err
	}
	pushHub, err := openPushHub(cfg.DataDir, cfg.RelayDomain, allow)
	if err != nil {
		blIdxDB.Close()
		evDB.Close()
		blobs.Close()
		return nil, nil, nil, nil, nil, err
	}

	startedAt := time.Now()
	relay := khatru.NewRelay()
	serviceScheme := "https"
	if strings.HasPrefix(cfg.RelayDomain, "127.0.0.1") || strings.HasPrefix(cfg.RelayDomain, "localhost") {
		serviceScheme = "http"
	}
	relay.ServiceURL = serviceScheme + "://" + cfg.RelayDomain
	relay.Info.Name = "Syke Personal Relay"
	relay.Info.Description = "Blind NIP-42 E2EE mailbox and Blossom encrypted blob locker"
	relay.UseEventstore(evDB, 500)

	relay.OnAuth = func(ctx context.Context, pubkey nostr.PubKey) {
		pushHub.MarkOnline(pubkey.Hex())
	}
	relay.OnDisconnect = func(ctx context.Context) {
		if pk, ok := khatru.GetAuthed(ctx); ok {
			pushHub.MarkOffline(pk.Hex())
		}
	}
	relay.OnEventSaved = func(ctx context.Context, evt nostr.Event) {
		if evt.Kind == 1059 {
			pushHub.NotifyGiftWrap(evt)
		}
	}

	relay.OnEvent = func(ctx context.Context, evt nostr.Event) (bool, string) {
		if len(evt.Content) > cfg.MaxEventContentBytes {
			return true, "invalid: event exceeds content cap"
		}
		if evt.Kind == 21059 {
			if (allow.IsAllowed(evt.PubKey) || allow.HasAllowedTargetTag(evt)) &&
				allow.PairingRateOK(evt.PubKey.Hex()) &&
				allow.PairingTargetRateOK(evt) {
				return false, ""
			}
			return true, "restricted: pairing event requires allowlisted sender/target or hit rate limit"
		}
		pk, ok := khatru.GetAuthed(ctx)
		if !ok {
			khatru.RequestAuth(ctx)
			return true, "auth-required: NIP-42 authentication required"
		}
		if !allow.IsAllowed(pk) {
			return true, "restricted: pubkey not in relay write allowlist"
		}
		if isOwnerProtectedControlEvent(evt) {
			if !allow.IsOwner(evt.PubKey) {
				return true, "restricted: control event must be signed by owner key"
			}
			if evt.Kind == 30000 {
				if _, reason := allow.ApplyOwnerListUpdate(evt); reason != "" {
					return true, reason
				}
			}
		}
		return false, ""
	}

	relay.OnRequest = func(ctx context.Context, filter nostr.Filter) (bool, string) {
		// Allow unauthenticated live ephemeral pairing subscriptions (kind:21059 targeting 1 pubkey)
		// so a brand-new laptop/iPad can receive its encrypted pair_approved cert before enrollment.
		if len(filter.Kinds) == 1 && filter.Kinds[0] == 21059 && len(filter.Tags["p"]) == 1 {
			return false, ""
		}
		pk, ok := khatru.GetAuthed(ctx)
		if !ok {
			khatru.RequestAuth(ctx)
			return true, "auth-required: NIP-42 authentication required to read"
		}
		if !allow.IsAllowed(pk) {
			return true, "restricted: pubkey not authorized to query this relay"
		}
		return false, ""
	}

	relay.OnCount = func(ctx context.Context, filter nostr.Filter) (bool, string) {
		pk, ok := khatru.GetAuthed(ctx)
		if !ok {
			khatru.RequestAuth(ctx)
			return true, "auth-required: NIP-42 authentication required to count"
		}
		if !allow.IsAllowed(pk) {
			return true, "restricted: pubkey not authorized to query this relay"
		}
		return false, ""
	}

	bl := blossom.New(relay, relay.ServiceURL)
	bl.Store = safeBlobIndex{blossom.EventStoreBlobIndexWrapper{Store: blIdxDB, ServiceURL: relay.ServiceURL}}
	bl.RejectUpload = func(ctx context.Context, auth *nostr.Event, size int, ext string) (bool, string, int) {
		if auth == nil || !allow.IsAllowed(auth.PubKey) {
			return true, "restricted: Blossom upload requires allowlisted kind:24242 auth", http.StatusForbidden
		}
		if err := validateAuthEventWindowAndAction(auth, "upload", "", ""); err != nil {
			return true, fmt.Sprintf("restricted: %v", err), http.StatusForbidden
		}
		if int64(size) > cfg.MaxBlobBytes {
			return true, "blob exceeds size limit", http.StatusRequestEntityTooLarge
		}
		if blobs.WouldExceedHardCap(int64(size)) {
			return true, "relay blob storage quota full", http.StatusInsufficientStorage
		}
		if meta := getReqMeta(ctx); meta != nil {
			meta.Uploader = auth.PubKey.Hex()
			for _, tag := range auth.Tags {
				if len(tag) >= 2 && tag[0] == "x" {
					meta.AuthXTags = append(meta.AuthXTags, strings.ToLower(strings.TrimSpace(tag[1])))
				}
			}
		}
		return false, "", 0
	}
	bl.RejectDelete = func(ctx context.Context, auth *nostr.Event, sha256 string, ext string) (bool, string, int) {
		if auth == nil || !allow.IsAllowed(auth.PubKey) {
			return true, "restricted: Blossom delete requires allowlisted auth", http.StatusForbidden
		}
		if err := validateAuthEventWindowAndAction(auth, "delete", "", sha256); err != nil {
			return true, fmt.Sprintf("restricted: %v", err), http.StatusForbidden
		}
		if !allow.IsOwner(auth.PubKey) {
			meta, ok := blobs.GetMeta(sha256)
			if ok && meta.Uploader != "" && meta.Uploader != auth.PubKey.Hex() {
				return true, "restricted: only owner or original uploader may delete this blob", http.StatusForbidden
			}
			if ok && meta.Uploader == "" {
				return true, "restricted: owner required to delete legacy blob", http.StatusForbidden
			}
		}
		return false, "", 0
	}
	bl.StoreBlob = func(ctx context.Context, hash string, ext string, body []byte) error {
		ttl := cfg.DefaultBlobTTLSeconds
		uploader := ""
		if meta := getReqMeta(ctx); meta != nil {
			if len(meta.AuthXTags) > 0 {
				matched := false
				hLower := strings.ToLower(strings.TrimSpace(hash))
				for _, xh := range meta.AuthXTags {
					if xh == hLower {
						matched = true
						break
					}
				}
				if !matched {
					return fmt.Errorf("uploaded payload sha256 does not match signed auth x tag")
				}
			}
			if meta.TTLSeconds > 0 {
				ttl = meta.TTLSeconds
			}
			uploader = meta.Uploader
		}
		return blobs.PutAtomic(hash, body, ttl, uploader)
	}
	bl.LoadBlob = func(ctx context.Context, hash string, ext string) (io.ReadSeeker, *url.URL, error) {
		f, err := blobs.Open(hash)
		if err != nil {
			return nil, nil, err
		}
		return f, nil, nil
	}
	bl.DeleteBlob = func(ctx context.Context, hash string, ext string) error {
		return blobs.Delete(hash)
	}

	mux := relay.Router()
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, r *http.Request) {
		cnt, used := blobs.Stats()
		owners, total := allow.Counts()
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"ok":              true,
			"version":         relayVersion,
			"relay_domain":    cfg.RelayDomain,
			"uptime_s":        int64(time.Since(startedAt).Seconds()),
			"blob_count":      cnt,
			"blob_bytes":      used,
			"blob_cap_bytes":  cfg.MaxTotalBlobBytes,
			"owner_count":     owners,
			"allowlist_count": total,
			"push_enabled":    true,
			"push_sub_count":  pushHub.SubscriptionCount(),
		})
	})
	vapidHandler := makePushVapidKeyHandler(pushHub)
	subHandler := makePushSubscribeHandler(pushHub, allow)
	mux.HandleFunc("GET /push/vapid-public-key", vapidHandler)
	mux.HandleFunc("OPTIONS /push/vapid-public-key", vapidHandler)
	mux.HandleFunc("PUT /push/subscribe", subHandler)
	mux.HandleFunc("DELETE /push/subscribe", subHandler)
	mux.HandleFunc("OPTIONS /push/subscribe", subHandler)
	servePublic := makePublicServeHandler(cfg.PublicDir)
	mux.HandleFunc("GET /public/{slug}", servePublic)
	mux.HandleFunc("GET /public/{slug}/{$}", servePublic)
	mux.HandleFunc("PUT /public/{slug}", makePublicPublishHandler(cfg.PublicDir, allow))
	mux.HandleFunc("DELETE /public/{slug}", makePublicDeleteHandler(cfg.PublicDir, allow))

	cleanup := func() {
		_ = pushHub.Close()
		blIdxDB.Close()
		evDB.Close()
		_ = blobs.Close()
	}
	return withRequestMeta(relay), evDB, blobs, allow, cleanup, nil
}

func isPersistentEvent(evt nostr.Event) bool {
	if evt.Kind == 30000 {
		return true
	}
	if evt.Kind == 30078 {
		for _, tag := range evt.Tags {
			if len(tag) >= 2 && tag[0] == "d" {
				if tag[1] == "syke-roster" || strings.HasPrefix(tag[1], "syke-revocation") {
					return true
				}
			}
		}
	}
	return false
}

// runEventGCOnce collects expired event IDs BEFORE deleting them outside the bbolt read iterator
// to guarantee zero bbolt read-while-write deadlocks.
func runEventGCOnce(evDB *boltdb.BoltBackend, retention time.Duration, now time.Time) int {
	const batchLimit = 500
	cutoff := nostr.Timestamp(now.Add(-retention).Unix())
	nowUnix := now.Unix()
	totalDeleted := 0

	// Pass 1: Retention cutoff (paginated via Until)
	cursor := cutoff
	for {
		var toDelete []nostr.ID
		var oldest nostr.Timestamp
		count := 0
		for evt := range evDB.QueryEvents(nostr.Filter{Until: cursor}, batchLimit) {
			count++
			if oldest == 0 || evt.CreatedAt < oldest {
				oldest = evt.CreatedAt
			}
			if isPersistentEvent(evt) {
				continue
			}
			toDelete = append(toDelete, evt.ID)
		}
		for _, id := range toDelete {
			if err := evDB.DeleteEvent(id); err == nil {
				totalDeleted++
			}
		}
		if count < batchLimit || oldest <= 1 || oldest >= cursor {
			break
		}
		cursor = oldest - 1
	}

	// Pass 2: NIP-40 expiration tag scan (paginated across remaining events)
	var expCursor nostr.Timestamp
	for {
		var toDelete []nostr.ID
		var oldest nostr.Timestamp
		count := 0
		flt := nostr.Filter{}
		if expCursor > 0 {
			flt.Until = expCursor
		}
		for evt := range evDB.QueryEvents(flt, batchLimit) {
			count++
			if oldest == 0 || evt.CreatedAt < oldest {
				oldest = evt.CreatedAt
			}
			if isPersistentEvent(evt) {
				continue
			}
			for _, tag := range evt.Tags {
				if len(tag) >= 2 && tag[0] == "expiration" {
					if ts, err := strconv.ParseInt(tag[1], 10, 64); err == nil && ts < nowUnix {
						toDelete = append(toDelete, evt.ID)
						break
					}
				}
			}
		}
		for _, id := range toDelete {
			if err := evDB.DeleteEvent(id); err == nil {
				totalDeleted++
			}
		}
		if count < batchLimit || oldest <= 1 || (expCursor > 0 && oldest >= expCursor) {
			break
		}
		expCursor = oldest - 1
	}

	return totalDeleted
}

func runEventGC(ctx context.Context, evDB *boltdb.BoltBackend, retention time.Duration) {
	ticker := time.NewTicker(6 * time.Hour)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			if removed := runEventGCOnce(evDB, retention, time.Now()); removed > 0 {
				slog.Info("event GC evicted expired events", "removed", removed)
			}
		}
	}
}

func main() {
	cfgPath := flag.String(
		"config",
		"/etc/syke-relay/config.json",
		"Path to syke-relay JSON config (optional; SYKE_* environment variables override it)",
	)
	flag.Parse()
	explicitConfig := false
	flag.Visit(func(f *flag.Flag) {
		if f.Name == "config" {
			explicitConfig = true
		}
	})

	cfg, err := resolveConfig(*cfgPath, explicitConfig, os.Getenv)
	if err != nil {
		slog.Error("failed to load config", "err", err)
		os.Exit(1)
	}

	relay, evDB, blobs, allow, cleanup, err := buildServer(cfg)
	if err != nil {
		slog.Error("failed to initialize syke-relay", "err", err)
		os.Exit(1)
	}
	defer cleanup()

	ownerCount, _ := allow.Counts()
	for _, warning := range startupWarnings(cfg, ownerCount) {
		slog.Warn(warning)
	}

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	// Background Blob GC every 15 minutes + Event GC every 6 hours
	go runEventGC(ctx, evDB, time.Duration(cfg.EventRetentionDays)*24*time.Hour)
	go func() {
		ticker := time.NewTicker(15 * time.Minute)
		defer ticker.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-ticker.C:
				if removed := blobs.RunGCOnce(); removed > 0 {
					slog.Info("blob GC evicted expired/excess blobs", "removed", removed)
				}
			}
		}
	}()

	// SIGHUP reloads allowlist.json cleanly without downtime
	hup := make(chan os.Signal, 1)
	signal.Notify(hup, syscall.SIGHUP)
	go func() {
		for {
			select {
			case <-ctx.Done():
				return
			case <-hup:
				if err := allow.Reload(); err != nil {
					slog.Warn("allowlist reload failed", "err", err)
				} else {
					owners, total := allow.Counts()
					slog.Info("allowlist reloaded", "owners", owners, "allowed", total)
				}
			}
		}
	}()

	srv := &http.Server{
		Addr:              cfg.ListenAddr,
		Handler:           relay,
		ReadHeaderTimeout: 10 * time.Second,
		IdleTimeout:       120 * time.Second,
	}

	go func() {
		<-ctx.Done()
		shCtx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		_ = srv.Shutdown(shCtx)
	}()

	slog.Info(
		"syke-relay listening",
		"addr", cfg.ListenAddr,
		"domain", cfg.RelayDomain,
		"data_dir", cfg.DataDir,
		"owners", ownerCount,
	)
	if err := srv.ListenAndServe(); err != nil && err != http.ErrServerClosed {
		slog.Error("http server error", "err", err)
		os.Exit(1)
	}
}
