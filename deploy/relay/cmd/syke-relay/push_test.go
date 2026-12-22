package main

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"fiatjaf.com/nostr"
)

func TestPushVapidKeyAndSubscribeAuthAndSSRFGuard(t *testing.T) {
	ownerSK := nostr.Generate()
	ownerPK := nostr.GetPublicKey(ownerSK)
	phoneSK := nostr.Generate()
	phonePK := nostr.GetPublicKey(phoneSK)
	strangerSK := nostr.Generate()

	cfg := testConfig(t, ownerPK.Hex(), phonePK.Hex())
	handler, _, _, _, cleanup, err := buildServer(cfg)
	if err != nil {
		t.Fatalf("buildServer: %v", err)
	}
	defer cleanup()

	// 1. Public VAPID key endpoint returns a valid 65-byte uncompressed P-256 key.
	reqKey := httptest.NewRequest(http.MethodGet, "/push/vapid-public-key", nil)
	recKey := httptest.NewRecorder()
	handler.ServeHTTP(recKey, reqKey)
	if recKey.Code != http.StatusOK {
		t.Fatalf("expected 200 on /push/vapid-public-key, got %d", recKey.Code)
	}
	var keyResp struct {
		OK        bool   `json:"ok"`
		PublicKey string `json:"public_key"`
	}
	if err := json.Unmarshal(recKey.Body.Bytes(), &keyResp); err != nil || !keyResp.OK {
		t.Fatalf("invalid VAPID response: %s", recKey.Body.String())
	}
	rawPub, err := base64.RawURLEncoding.DecodeString(keyResp.PublicKey)
	if err != nil || len(rawPub) != 65 || rawPub[0] != 0x04 {
		t.Fatalf("expected 65-byte uncompressed P-256 key, got len=%d err=%v", len(rawPub), err)
	}

	subBody := []byte(`{"endpoint":"https://web.push.apple.com/QTestEndpoint123","keys":{"p256dh":"abc","auth":"def"}}`)
	subHash := sha256Hex(subBody)

	// 2. Stranger cannot subscribe.
	reqBad := httptest.NewRequest(http.MethodPut, "/push/subscribe", bytes.NewReader(subBody))
	reqBad.Header.Set("Authorization", signedAuthHeader(t, strangerSK, pushActionSubscribe, "", subHash, 120))
	recBad := httptest.NewRecorder()
	handler.ServeHTTP(recBad, reqBad)
	if recBad.Code != http.StatusForbidden {
		t.Fatalf("expected 403 for stranger subscribe, got %d", recBad.Code)
	}

	// 3. SSRF guard rejects private/loopback/http endpoints even for allowlisted devices.
	for _, badEp := range []string{
		"http://web.push.apple.com/insecure",
		"https://127.0.0.1/ssrf",
		"https://169.254.169.254/latest/meta-data/",
		"https://10.0.0.1/internal",
		"https://push.local/test",
	} {
		badBody := []byte(`{"endpoint":"` + badEp + `","keys":{"p256dh":"a","auth":"b"}}`)
		reqSSRF := httptest.NewRequest(http.MethodPut, "/push/subscribe", bytes.NewReader(badBody))
		reqSSRF.Header.Set("Authorization", signedAuthHeader(t, phoneSK, pushActionSubscribe, "", sha256Hex(badBody), 120))
		recSSRF := httptest.NewRecorder()
		handler.ServeHTTP(recSSRF, reqSSRF)
		if recSSRF.Code != http.StatusBadRequest {
			t.Fatalf("expected 400 SSRF rejection for %s, got %d", badEp, recSSRF.Code)
		}
	}

	// 4. Allowlisted paired phone can subscribe and unsubscribe cleanly.
	reqOK := httptest.NewRequest(http.MethodPut, "/push/subscribe", bytes.NewReader(subBody))
	reqOK.Header.Set("Authorization", signedAuthHeader(t, phoneSK, pushActionSubscribe, "", subHash, 120))
	recOK := httptest.NewRecorder()
	handler.ServeHTTP(recOK, reqOK)
	if recOK.Code != http.StatusOK {
		t.Fatalf("expected 200 on subscribe, got %d: %s", recOK.Code, recOK.Body.String())
	}

	reqDel := httptest.NewRequest(http.MethodDelete, "/push/subscribe", nil)
	reqDel.Header.Set("Authorization", signedAuthHeader(t, phoneSK, pushActionUnsub, "", "", 120))
	recDel := httptest.NewRecorder()
	handler.ServeHTTP(recDel, reqDel)
	if recDel.Code != http.StatusOK {
		t.Fatalf("expected 200 on unsubscribe, got %d", recDel.Code)
	}
}

func TestPushHubOnlineSuppressionCoalescingAnd410Pruning(t *testing.T) {
	ownerSK := nostr.Generate()
	ownerPK := nostr.GetPublicKey(ownerSK)
	phoneSK := nostr.Generate()
	phonePK := nostr.GetPublicKey(phoneSK)

	cfg := testConfig(t, ownerPK.Hex(), phonePK.Hex())
	allow, err := newAllowlist(cfg.AllowlistPath, cfg.DataDir+"/allowlist-state.json", cfg.OwnerPubkeys)
	if err != nil {
		t.Fatal(err)
	}
	hub, err := openPushHub(cfg.DataDir, cfg.RelayDomain, allow)
	if err != nil {
		t.Fatal(err)
	}
	defer hub.Close()
	hub.allowLoopbackForTest = true
	hub.client = newSafePushHTTPClient(true)
	hub.cooldown = 150 * time.Millisecond

	var hits atomic.Int32
	var returnCode atomic.Int32
	returnCode.Store(http.StatusCreated)
	var lastAuth atomic.Value

	pushServer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		lastAuth.Store(r.Header.Get("Authorization"))
		w.WriteHeader(int(returnCode.Load()))
	}))
	defer pushServer.Close()

	if err := hub.UpsertSubscription(phonePK.Hex(), pushSubscription{
		Endpoint: pushServer.URL + "/sub/1",
		Keys:     pushSubscriptionKeys{P256dh: "p", Auth: "a"},
	}); err != nil {
		t.Fatalf("UpsertSubscription: %v", err)
	}

	silentEvt := nostr.Event{
		Kind: 1059,
		Tags: nostr.Tags{{"p", phonePK.Hex()}},
	}
	giftEvt := nostr.Event{
		Kind: 1059,
		Tags: nostr.Tags{{"p", phonePK.Hex()}, {"push", "1"}},
	}

	// 0. Background sync gift wraps without an explicit ["push", "1"] tag stay silent.
	hub.NotifyGiftWrap(silentEvt)
	hub.inflight.Wait()
	if hits.Load() != 0 {
		t.Fatalf("expected 0 pushes for silent untagged kind:1059, got %d", hits.Load())
	}

	// 1. Online suppression: while phone has active WS, zero push calls fire.
	hub.MarkOnline(phonePK.Hex())
	hub.NotifyGiftWrap(giftEvt)
	hub.inflight.Wait()
	if hits.Load() != 0 {
		t.Fatalf("expected 0 pushes while device is online, got %d", hits.Load())
	}

	// 2. Offline trigger + coalescing: burst of 3 events fires exactly 1 VAPID POST.
	hub.MarkOffline(phonePK.Hex())
	hub.NotifyGiftWrap(giftEvt)
	hub.NotifyGiftWrap(giftEvt)
	hub.NotifyGiftWrap(giftEvt)
	hub.inflight.Wait()
	if hits.Load() != 1 {
		t.Fatalf("expected 1 coalesced push while offline, got %d", hits.Load())
	}
	authStr, _ := lastAuth.Load().(string)
	if !strings.HasPrefix(authStr, "vapid t=") || !strings.Contains(authStr, ", k="+hub.PublicKey()) {
		t.Fatalf("unexpected VAPID Authorization header: %q", authStr)
	}

	// 3. 410 Gone prunes dead subscription automatically.
	time.Sleep(180 * time.Millisecond)
	returnCode.Store(http.StatusGone)
	hub.NotifyGiftWrap(giftEvt)
	hub.inflight.Wait()
	if hub.SubscriptionCount() != 0 {
		t.Fatalf("expected dead subscription pruned on 410 Gone, count=%d", hub.SubscriptionCount())
	}
}
