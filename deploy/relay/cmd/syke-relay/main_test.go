package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	"fiatjaf.com/nostr"
)

func testConfig(t *testing.T, ownerHex string, staticAllowed ...string) Config {
	t.Helper()
	dir := t.TempDir()
	allowPath := filepath.Join(dir, "allowlist.json")
	raw, _ := json.Marshal(allowlistFile{
		OwnerPubkeys:   []string{ownerHex},
		AllowedPubkeys: staticAllowed,
	})
	if err := os.WriteFile(allowPath, raw, 0o600); err != nil {
		t.Fatal(err)
	}
	cfg := defaultConfig()
	cfg.RelayDomain = "127.0.0.1:3334"
	cfg.DataDir = filepath.Join(dir, "data")
	cfg.PublicDir = filepath.Join(dir, "public")
	cfg.AllowlistPath = allowPath
	cfg.MaxTotalBlobBytes = 1024 * 1024
	return cfg
}

func signedAuthHeader(
	t *testing.T,
	sk [32]byte,
	action string,
	slug string,
	shaHex string,
	expOffsetSec int64,
) string {
	t.Helper()
	now := time.Now().Unix()
	tags := nostr.Tags{
		{"t", action},
		{"expiration", strconv.FormatInt(now+expOffsetSec, 10)},
	}
	if slug != "" {
		tags = append(tags, nostr.Tag{"slug", slug})
	}
	if shaHex != "" {
		tags = append(tags, nostr.Tag{"x", shaHex})
	}
	evt := nostr.Event{
		Kind:      24242,
		CreatedAt: nostr.Timestamp(now),
		Content:   "authorize " + action,
		Tags:      tags,
	}
	if err := evt.Sign(sk); err != nil {
		t.Fatal(err)
	}
	raw, _ := json.Marshal(evt)
	return "Nostr " + base64.StdEncoding.EncodeToString(raw)
}

func sha256Hex(b []byte) string {
	sum := sha256.Sum256(b)
	return hex.EncodeToString(sum[:])
}

func TestHealthzAndPublicPublishAuth(t *testing.T) {
	ownerSK := nostr.Generate()
	ownerPK := nostr.GetPublicKey(ownerSK)
	strangerSK := nostr.Generate()

	cfg := testConfig(t, ownerPK.Hex())
	handler, _, _, _, cleanup, err := buildServer(cfg)
	if err != nil {
		t.Fatalf("buildServer: %v", err)
	}
	defer cleanup()

	// 1. /healthz returns clean status JSON
	req := httptest.NewRequest(http.MethodGet, "/healthz", nil)
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200 on /healthz, got %d", rec.Code)
	}
	var health map[string]any
	if err := json.Unmarshal(rec.Body.Bytes(), &health); err != nil {
		t.Fatalf("invalid healthz JSON: %v", err)
	}
	if health["ok"] != true {
		t.Fatalf("expected ok=true, got %v", health)
	}

	body := []byte("<h1>hello</h1>")
	bodyHash := sha256Hex(body)

	// 2. Stranger rejected on PUT /public/demo
	reqBad := httptest.NewRequest(http.MethodPut, "/public/demo", bytes.NewReader(body))
	reqBad.Header.Set("Authorization", signedAuthHeader(t, strangerSK, "public", "demo", bodyHash, 120))
	recBad := httptest.NewRecorder()
	handler.ServeHTTP(recBad, reqBad)
	if recBad.Code != http.StatusForbidden {
		t.Fatalf("expected 403 for stranger publish, got %d", recBad.Code)
	}

	// 3. Cross-endpoint replay: owner Blossom upload token rejected on PUT /public/demo
	reqReplay := httptest.NewRequest(http.MethodPut, "/public/demo", bytes.NewReader(body))
	reqReplay.Header.Set("Authorization", signedAuthHeader(t, ownerSK, "upload", "", bodyHash, 120))
	recReplay := httptest.NewRecorder()
	handler.ServeHTTP(recReplay, reqReplay)
	if recReplay.Code != http.StatusForbidden {
		t.Fatalf("expected 403 for replayed upload auth on /public/demo, got %d", recReplay.Code)
	}

	// 4. Wrong slug rejected
	reqSlug := httptest.NewRequest(http.MethodPut, "/public/demo", bytes.NewReader(body))
	reqSlug.Header.Set("Authorization", signedAuthHeader(t, ownerSK, "public", "other-slug", bodyHash, 120))
	recSlug := httptest.NewRecorder()
	handler.ServeHTTP(recSlug, reqSlug)
	if recSlug.Code != http.StatusForbidden {
		t.Fatalf("expected 403 for mismatched slug tag, got %d", recSlug.Code)
	}

	// 5. Overlong 30d auth token rejected
	reqLongExp := httptest.NewRequest(http.MethodPut, "/public/demo", bytes.NewReader(body))
	reqLongExp.Header.Set("Authorization", signedAuthHeader(t, ownerSK, "public", "demo", bodyHash, 30*86400))
	recLongExp := httptest.NewRecorder()
	handler.ServeHTTP(recLongExp, reqLongExp)
	if recLongExp.Code != http.StatusForbidden {
		t.Fatalf("expected 403 for >5m expiration token, got %d", recLongExp.Code)
	}

	// 6. Owner succeeds on PUT /public/demo with scoped t=public + slug + x + short expiration
	reqOk := httptest.NewRequest(http.MethodPut, "/public/demo", bytes.NewReader(body))
	reqOk.Header.Set("Authorization", signedAuthHeader(t, ownerSK, "public", "demo", bodyHash, 120))
	recOk := httptest.NewRecorder()
	handler.ServeHTTP(recOk, reqOk)
	if recOk.Code != http.StatusOK {
		t.Fatalf("expected 200 for owner publish, got %d: %s", recOk.Code, recOk.Body.String())
	}
	got, err := os.ReadFile(filepath.Join(cfg.PublicDir, "demo", "index.html"))
	if err != nil || string(got) != "<h1>hello</h1>" {
		t.Fatalf("unexpected static file: %q err=%v", string(got), err)
	}

	// 7. PUT auth cannot replay on DELETE /public/demo; scoped public_delete succeeds
	reqDelBad := httptest.NewRequest(http.MethodDelete, "/public/demo", nil)
	reqDelBad.Header.Set("Authorization", signedAuthHeader(t, ownerSK, "public", "demo", bodyHash, 120))
	recDelBad := httptest.NewRecorder()
	handler.ServeHTTP(recDelBad, reqDelBad)
	if recDelBad.Code != http.StatusForbidden {
		t.Fatalf("expected 403 for PUT auth replayed on DELETE, got %d", recDelBad.Code)
	}

	reqDelOk := httptest.NewRequest(http.MethodDelete, "/public/demo", nil)
	reqDelOk.Header.Set("Authorization", signedAuthHeader(t, ownerSK, "public_delete", "demo", "", 120))
	recDelOk := httptest.NewRecorder()
	handler.ServeHTTP(recDelOk, reqDelOk)
	if recDelOk.Code != http.StatusNoContent {
		t.Fatalf("expected 204 for owner public_delete, got %d", recDelOk.Code)
	}
}

func TestBlossomUploadTTLAndScopedDelete(t *testing.T) {
	ownerSK := nostr.Generate()
	ownerPK := nostr.GetPublicKey(ownerSK)
	dev1SK := nostr.Generate()
	dev1PK := nostr.GetPublicKey(dev1SK)
	dev2SK := nostr.Generate()
	dev2PK := nostr.GetPublicKey(dev2SK)

	cfg := testConfig(t, ownerPK.Hex(), dev1PK.Hex(), dev2PK.Hex())
	handler, _, blobs, _, cleanup, err := buildServer(cfg)
	if err != nil {
		t.Fatalf("buildServer: %v", err)
	}
	defer cleanup()

	payload := []byte("e2ee-ciphertext-page-blob")
	h := sha256Hex(payload)

	// 1. Reject 30d bearer auth token on Blossom /upload
	reqLong := httptest.NewRequest(http.MethodPut, "/upload", bytes.NewReader(payload))
	reqLong.Header.Set("Content-Length", strconv.Itoa(len(payload)))
	reqLong.Header.Set("Content-Type", "application/octet-stream")
	reqLong.Header.Set("Authorization", signedAuthHeader(t, dev1SK, "upload", "", h, 30*86400))
	recLong := httptest.NewRecorder()
	handler.ServeHTTP(recLong, reqLong)
	if recLong.Code != http.StatusForbidden {
		t.Fatalf("expected 403 for 30d Blossom auth token, got %d: %s", recLong.Code, recLong.Body.String())
	}

	// 2. Upload by dev1 with explicit X-Syke-TTL=7200 succeeds and stores TTL + uploader
	reqUp := httptest.NewRequest(http.MethodPut, "/upload", bytes.NewReader(payload))
	reqUp.Header.Set("Content-Length", strconv.Itoa(len(payload)))
	reqUp.Header.Set("Content-Type", "application/octet-stream")
	reqUp.Header.Set("Authorization", signedAuthHeader(t, dev1SK, "upload", "", h, 180))
	reqUp.Header.Set("X-Syke-TTL", "7200")
	recUp := httptest.NewRecorder()
	handler.ServeHTTP(recUp, reqUp)
	if recUp.Code != http.StatusOK {
		t.Fatalf("expected 200 for Blossom upload, got %d: %s", recUp.Code, recUp.Body.String())
	}
	meta, ok := blobs.GetMeta(h)
	if !ok {
		t.Fatal("expected blob metadata stored")
	}
	if meta.Uploader != dev1PK.Hex() {
		t.Fatalf("expected uploader %s, got %s", dev1PK.Hex(), meta.Uploader)
	}
	gotTTL := meta.ExpiresAt - meta.CreatedAt
	if gotTTL != 7200 {
		t.Fatalf("expected X-Syke-TTL 7200 to be honored, got %d", gotTTL)
	}

	// 3. dev2 (different non-owner peer) CANNOT delete dev1's blob
	reqDel2 := httptest.NewRequest(http.MethodDelete, "/"+h, nil)
	reqDel2.Header.Set("Authorization", signedAuthHeader(t, dev2SK, "delete", "", h, 180))
	recDel2 := httptest.NewRecorder()
	handler.ServeHTTP(recDel2, reqDel2)
	if recDel2.Code != http.StatusForbidden {
		t.Fatalf("expected 403 when non-owner non-uploader deletes blob, got %d", recDel2.Code)
	}

	// 4. dev1 (original uploader) CAN delete its own blob
	reqDel1 := httptest.NewRequest(http.MethodDelete, "/"+h, nil)
	reqDel1.Header.Set("Authorization", signedAuthHeader(t, dev1SK, "delete", "", h, 180))
	recDel1 := httptest.NewRecorder()
	handler.ServeHTTP(recDel1, reqDel1)
	if recDel1.Code != http.StatusOK && recDel1.Code != http.StatusNoContent {
		t.Fatalf("expected 200/204 when original uploader deletes blob, got %d: %s", recDel1.Code, recDel1.Body.String())
	}
}

func TestEventGCNoDeadlockAndExemptsRoster(t *testing.T) {
	ownerSK := nostr.Generate()
	ownerPK := nostr.GetPublicKey(ownerSK)
	cfg := testConfig(t, ownerPK.Hex())
	_, evDB, _, _, cleanup, err := buildServer(cfg)
	if err != nil {
		t.Fatalf("buildServer: %v", err)
	}
	defer cleanup()

	now := time.Now()
	oldTS := nostr.Timestamp(now.Add(-40 * 24 * time.Hour).Unix())
	freshTS := nostr.Timestamp(now.Add(-1 * time.Hour).Unix())

	signAndSave := func(evt nostr.Event) nostr.ID {
		if err := evt.Sign(ownerSK); err != nil {
			t.Fatal(err)
		}
		if err := evDB.SaveEvent(evt); err != nil {
			t.Fatal(err)
		}
		return evt.ID
	}

	expiredOldID := signAndSave(nostr.Event{
		Kind:      1059,
		CreatedAt: oldTS,
		Content:   "old-gift-wrap",
	})
	expiredTagID := signAndSave(nostr.Event{
		Kind:      1059,
		CreatedAt: freshTS,
		Tags:      nostr.Tags{{"expiration", strconv.FormatInt(now.Add(-10*time.Minute).Unix(), 10)}},
		Content:   "nip40-expired",
	})
	freshKeepID := signAndSave(nostr.Event{
		Kind:      1059,
		CreatedAt: freshTS,
		Content:   "fresh-gift-wrap",
	})
	allowlistID := signAndSave(nostr.Event{
		Kind:      30000,
		CreatedAt: oldTS,
		Tags:      nostr.Tags{{"d", "syke-allowlist"}},
		Content:   "allowlist",
	})
	rosterID := signAndSave(nostr.Event{
		Kind:      30078,
		CreatedAt: oldTS,
		Tags:      nostr.Tags{{"d", "syke-roster"}},
		Content:   `{"roster_seq":1}`,
	})
	revokeID := signAndSave(nostr.Event{
		Kind:      30078,
		CreatedAt: oldTS,
		Tags:      nostr.Tags{{"d", "syke-revocation:deadbeef"}},
		Content:   `{"revoked":"deadbeef"}`,
	})

	done := make(chan int, 1)
	go func() {
		done <- runEventGCOnce(evDB, 30*24*time.Hour, now)
	}()

	select {
	case deleted := <-done:
		if deleted != 2 {
			t.Fatalf("expected 2 expired events deleted, got %d", deleted)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("runEventGCOnce deadlocked on bbolt!")
	}

	remaining := make(map[nostr.ID]bool)
	for evt := range evDB.QueryEvents(nostr.Filter{}, 100) {
		remaining[evt.ID] = true
	}
	if remaining[expiredOldID] || remaining[expiredTagID] {
		t.Fatal("expired events should have been deleted")
	}
	for _, keep := range []nostr.ID{freshKeepID, allowlistID, rosterID, revokeID} {
		if !remaining[keep] {
			t.Fatalf("expected persistent/fresh event %s to survive GC", keep.Hex())
		}
	}
}

func TestAllowlistMonotonicAndRevokeOverridesStatic(t *testing.T) {
	ownerSK := nostr.Generate()
	ownerPK := nostr.GetPublicKey(ownerSK)
	dev1SK := nostr.Generate()
	dev1PK := nostr.GetPublicKey(dev1SK)
	dev2SK := nostr.Generate()
	dev2PK := nostr.GetPublicKey(dev2SK)

	// Start with dev1 in static allowlist.json
	cfg := testConfig(t, ownerPK.Hex(), dev1PK.Hex())
	_, _, _, allow, cleanup, err := buildServer(cfg)
	if err != nil {
		t.Fatalf("buildServer: %v", err)
	}
	defer cleanup()

	if !allow.IsAllowed(dev1PK) {
		t.Fatal("dev1 should start allowed from static bootstrap")
	}

	// Non-owner cannot modify allowlist
	forged := nostr.Event{
		Kind:      30000,
		CreatedAt: nostr.Timestamp(time.Now().Unix()),
		Tags:      nostr.Tags{{"d", "syke-allowlist"}, {"p", dev2PK.Hex()}},
	}
	_ = forged.Sign(dev1SK)
	if ok, _ := allow.ApplyOwnerListUpdate(forged); ok {
		t.Fatal("non-owner allowlist event must be rejected")
	}

	// Owner revokes dev1 and enrolls dev2 via kind:30000
	t2 := nostr.Timestamp(time.Now().Unix())
	revokeDev1 := nostr.Event{
		Kind:      30000,
		CreatedAt: t2,
		Tags:      nostr.Tags{{"d", "syke-allowlist"}, {"p", ownerPK.Hex()}, {"p", dev2PK.Hex()}},
	}
	_ = revokeDev1.Sign(ownerSK)
	if ok, reason := allow.ApplyOwnerListUpdate(revokeDev1); !ok {
		t.Fatalf("owner allowlist update failed: %s", reason)
	}
	if allow.IsAllowed(dev1PK) {
		t.Fatal("static allowed_pubkeys must NOT override dynamic owner revocation")
	}
	if !allow.IsAllowed(dev2PK) {
		t.Fatal("dev2 should be allowed after owner update")
	}

	// Stale older owner event must NOT re-admit dev1
	stale := nostr.Event{
		Kind:      30000,
		CreatedAt: t2 - 60,
		Tags:      nostr.Tags{{"d", "syke-allowlist"}, {"p", ownerPK.Hex()}, {"p", dev1PK.Hex()}},
	}
	_ = stale.Sign(ownerSK)
	if ok, _ := allow.ApplyOwnerListUpdate(stale); ok {
		t.Fatal("stale older allowlist event must be rejected")
	}
	if allow.IsAllowed(dev1PK) {
		t.Fatal("dev1 must remain revoked after stale replay")
	}

	// Reload from disk preserves monotonic state and revocation
	if err := allow.Reload(); err != nil {
		t.Fatalf("allow.Reload: %v", err)
	}
	if allow.IsAllowed(dev1PK) || !allow.IsAllowed(dev2PK) {
		t.Fatal("reloaded dynamic allowlist lost revocation state")
	}
}

func TestPairingRateMapBoundedUnderThrowawayFlood(t *testing.T) {
	ownerSK := nostr.Generate()
	ownerPK := nostr.GetPublicKey(ownerSK)
	cfg := testConfig(t, ownerPK.Hex())
	_, _, _, allow, cleanup, err := buildServer(cfg)
	if err != nil {
		t.Fatalf("buildServer: %v", err)
	}
	defer cleanup()

	for i := 0; i < maxPairRateKeys+500; i++ {
		allow.PairingRateOK(fmt.Sprintf("throwaway-%04d", i))
	}
	if got := allow.PairRateMapSize(); got > maxPairRateKeys {
		t.Fatalf("pairHits map grew unbounded: got %d > max %d", got, maxPairRateKeys)
	}
}

func envMap(vals map[string]string) func(string) string {
	return func(k string) string { return vals[k] }
}

func TestResolveConfigFromEnvWithoutConfigFile(t *testing.T) {
	ownerHex := nostr.GetPublicKey(nostr.Generate()).Hex()
	missing := filepath.Join(t.TempDir(), "absent.json")

	cfg, err := resolveConfig(missing, false, envMap(map[string]string{
		"SYKE_DATA_DIR":      "/data",
		"SYKE_RELAY_DOMAIN":  " https://relay.example.com/ ",
		"SYKE_OWNER_PUBKEYS": strings.ToUpper(ownerHex) + ", " + ownerHex + "\n",
	}))
	if err != nil {
		t.Fatalf("resolveConfig: %v", err)
	}
	if cfg.DataDir != "/data" ||
		cfg.PublicDir != filepath.Join("/data", "public") ||
		cfg.AllowlistPath != filepath.Join("/data", "allowlist.json") {
		t.Fatalf("SYKE_DATA_DIR not applied: %+v", cfg)
	}
	if cfg.RelayDomain != "relay.example.com" {
		t.Fatalf("expected normalized relay domain, got %q", cfg.RelayDomain)
	}
	if len(cfg.OwnerPubkeys) != 1 || cfg.OwnerPubkeys[0] != ownerHex {
		t.Fatalf("expected one lowercased deduped owner, got %v", cfg.OwnerPubkeys)
	}
	if cfg.ListenAddr != "127.0.0.1:3334" {
		t.Fatalf("listen addr should stay default without PORT, got %q", cfg.ListenAddr)
	}

	if _, err := resolveConfig(missing, true, envMap(nil)); err == nil {
		t.Fatal("an explicit --config path that does not exist must fail")
	}
}

func TestResolveConfigEnvOverridesFileValues(t *testing.T) {
	path := filepath.Join(t.TempDir(), "config.json")
	raw, _ := json.Marshal(map[string]any{
		"listen_addr":   "127.0.0.1:9999",
		"relay_domain":  "file.example.org",
		"owner_pubkeys": []string{strings.Repeat("a", 64)},
	})
	if err := os.WriteFile(path, raw, 0o600); err != nil {
		t.Fatal(err)
	}

	fromFile, err := resolveConfig(path, true, envMap(nil))
	if err != nil {
		t.Fatalf("resolveConfig: %v", err)
	}
	if fromFile.ListenAddr != "127.0.0.1:9999" || fromFile.RelayDomain != "file.example.org" {
		t.Fatalf("file values not loaded: %+v", fromFile)
	}

	merged, err := resolveConfig(path, true, envMap(map[string]string{
		"SYKE_RELAY_DOMAIN":  "env.example.org",
		"SYKE_OWNER_PUBKEYS": strings.Repeat("b", 64),
	}))
	if err != nil {
		t.Fatalf("resolveConfig: %v", err)
	}
	if merged.RelayDomain != "env.example.org" {
		t.Fatalf("env domain should win, got %q", merged.RelayDomain)
	}
	if len(merged.OwnerPubkeys) != 2 {
		t.Fatalf("env owners should merge with file owners, got %v", merged.OwnerPubkeys)
	}
}

func TestResolveConfigPortAndListen(t *testing.T) {
	cfg, err := resolveConfig("", false, envMap(map[string]string{"PORT": "8080"}))
	if err != nil {
		t.Fatalf("resolveConfig: %v", err)
	}
	if cfg.ListenAddr != "0.0.0.0:8080" {
		t.Fatalf("PORT should listen on all interfaces, got %q", cfg.ListenAddr)
	}

	cfg, err = resolveConfig("", false, envMap(map[string]string{
		"PORT":              "8080",
		"SYKE_RELAY_LISTEN": "127.0.0.1:4000",
	}))
	if err != nil {
		t.Fatalf("resolveConfig: %v", err)
	}
	if cfg.ListenAddr != "127.0.0.1:4000" {
		t.Fatalf("SYKE_RELAY_LISTEN should win over PORT, got %q", cfg.ListenAddr)
	}

	for _, bad := range []string{"http", "0", "70000"} {
		if _, err := resolveConfig("", false, envMap(map[string]string{"PORT": bad})); err == nil {
			t.Fatalf("PORT=%q must be rejected", bad)
		}
	}
}

func TestResolveConfigRejectsMalformedOwnerPubkey(t *testing.T) {
	_, err := resolveConfig("", false, envMap(map[string]string{"SYKE_OWNER_PUBKEYS": "npub1notahexkey"}))
	if err == nil || !strings.Contains(err.Error(), "syke setup relay id") {
		t.Fatalf("expected actionable error for malformed owner pubkey, got %v", err)
	}
}

func TestEnvOwnerAuthorizesWithoutAllowlistFile(t *testing.T) {
	ownerSK := nostr.Generate()
	ownerPK := nostr.GetPublicKey(ownerSK)
	dir := t.TempDir()

	cfg, err := resolveConfig("", false, envMap(map[string]string{
		"SYKE_DATA_DIR":      dir,
		"SYKE_RELAY_DOMAIN":  "127.0.0.1:3334",
		"SYKE_OWNER_PUBKEYS": ownerPK.Hex(),
	}))
	if err != nil {
		t.Fatalf("resolveConfig: %v", err)
	}
	if _, err := os.Stat(cfg.AllowlistPath); !os.IsNotExist(err) {
		t.Fatalf("test expects no allowlist.json, stat err=%v", err)
	}
	handler, _, _, allow, cleanup, err := buildServer(cfg)
	if err != nil {
		t.Fatalf("buildServer: %v", err)
	}
	defer cleanup()

	if !allow.IsOwner(ownerPK) {
		t.Fatal("SYKE_OWNER_PUBKEYS owner must be an owner without allowlist.json")
	}
	if err := allow.Reload(); err != nil {
		t.Fatalf("Reload: %v", err)
	}
	if !allow.IsOwner(ownerPK) {
		t.Fatal("bootstrap owner must survive a SIGHUP reload")
	}
	owners, _ := allow.Counts()
	if warnings := startupWarnings(cfg, owners); len(warnings) != 0 {
		t.Fatalf("configured relay should start without warnings, got %v", warnings)
	}

	body := []byte("<h1>env owner</h1>")
	req := httptest.NewRequest(http.MethodPut, "/public/env-owner", bytes.NewReader(body))
	req.Header.Set("Authorization", signedAuthHeader(t, ownerSK, "public", "env-owner", sha256Hex(body), 120))
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("env owner publish expected 200, got %d: %s", rec.Code, rec.Body.String())
	}
	if _, err := os.Stat(filepath.Join(dir, "public", "env-owner", "index.html")); err != nil {
		t.Fatalf("public page should land under SYKE_DATA_DIR/public: %v", err)
	}
}

func TestStartupWarningsAreLoudWhenUnconfigured(t *testing.T) {
	warnings := startupWarnings(defaultConfig(), 0)
	joined := strings.Join(warnings, "\n")
	if !strings.Contains(joined, "NO OWNER PUBKEYS CONFIGURED") ||
		!strings.Contains(joined, "SYKE_OWNER_PUBKEYS") ||
		!strings.Contains(joined, "SYKE_RELAY_DOMAIN") {
		t.Fatalf("expected owner and domain warnings, got %q", joined)
	}
}

func TestPublicPageServedWithSandboxHeaders(t *testing.T) {
	ownerSK := nostr.Generate()
	ownerPK := nostr.GetPublicKey(ownerSK)
	cfg := testConfig(t, ownerPK.Hex())
	handler, _, _, _, cleanup, err := buildServer(cfg)
	if err != nil {
		t.Fatalf("buildServer: %v", err)
	}
	defer cleanup()

	body := []byte("<!doctype html><h1>public hello</h1>")
	put := httptest.NewRequest(http.MethodPut, "/public/hello-world", bytes.NewReader(body))
	put.Header.Set("Authorization", signedAuthHeader(t, ownerSK, "public", "hello-world", sha256Hex(body), 120))
	putRec := httptest.NewRecorder()
	handler.ServeHTTP(putRec, put)
	if putRec.Code != http.StatusOK {
		t.Fatalf("owner publish expected 200, got %d: %s", putRec.Code, putRec.Body.String())
	}

	for _, path := range []string{"/public/hello-world", "/public/hello-world/"} {
		rec := httptest.NewRecorder()
		handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, path, nil))
		if rec.Code != http.StatusOK {
			t.Fatalf("GET %s expected 200, got %d", path, rec.Code)
		}
		if rec.Body.String() != string(body) {
			t.Fatalf("GET %s served %q", path, rec.Body.String())
		}
		hdr := rec.Header()
		if !strings.HasPrefix(hdr.Get("Content-Security-Policy"), "sandbox allow-scripts") ||
			!strings.Contains(hdr.Get("Content-Security-Policy"), "connect-src 'none'") {
			t.Fatalf("missing sandbox CSP: %q", hdr.Get("Content-Security-Policy"))
		}
		if hdr.Get("X-Content-Type-Options") != "nosniff" {
			t.Fatal("missing nosniff")
		}
		if !strings.HasPrefix(hdr.Get("Content-Type"), "text/html") {
			t.Fatalf("unexpected content type %q", hdr.Get("Content-Type"))
		}
	}

	headRec := httptest.NewRecorder()
	handler.ServeHTTP(headRec, httptest.NewRequest(http.MethodHead, "/public/hello-world", nil))
	if headRec.Code != http.StatusOK || headRec.Body.Len() != 0 {
		t.Fatalf("HEAD expected 200 with empty body, got %d (%d bytes)", headRec.Code, headRec.Body.Len())
	}

	secret := filepath.Join(t.TempDir(), "secret.html")
	if err := os.WriteFile(secret, []byte("outside public dir"), 0o600); err != nil {
		t.Fatal(err)
	}
	linkDir := filepath.Join(cfg.PublicDir, "linked")
	if err := os.MkdirAll(linkDir, 0o750); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(secret, filepath.Join(linkDir, "index.html")); err != nil {
		t.Fatal(err)
	}

	for _, path := range []string{
		"/public/missing-page",
		"/public/Hello",
		"/public/a",
		"/public/..%2fsecret",
		"/public/linked",
	} {
		rec := httptest.NewRecorder()
		handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, path, nil))
		if rec.Code != http.StatusNotFound {
			t.Fatalf("GET %s expected 404, got %d", path, rec.Code)
		}
		if strings.Contains(rec.Body.String(), "outside public dir") {
			t.Fatalf("GET %s leaked a file outside the public dir", path)
		}
	}
}

// The CLI's write-access probe (`syke setup relay check`, `syke peers pair`) depends on this.
func TestUploadCheckProbeIsNonMutatingAndAuthScoped(t *testing.T) {
	ownerSK := nostr.Generate()
	ownerPK := nostr.GetPublicKey(ownerSK)
	strangerSK := nostr.Generate()
	cfg := testConfig(t, ownerPK.Hex())
	handler, _, blobs, _, cleanup, err := buildServer(cfg)
	if err != nil {
		t.Fatalf("buildServer: %v", err)
	}
	defer cleanup()

	probe := func(sk [32]byte) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodHead, "/upload", nil)
		req.Header.Set("Authorization", signedAuthHeader(t, sk, "upload", "", "", 120))
		req.Header.Set("X-Content-Length", "0")
		rec := httptest.NewRecorder()
		handler.ServeHTTP(rec, req)
		return rec
	}

	if rec := probe(ownerSK); rec.Code != http.StatusOK {
		t.Fatalf("owner probe expected 200, got %d (%s)", rec.Code, rec.Header().Get("X-Reason"))
	}
	stranger := probe(strangerSK)
	if stranger.Code != http.StatusForbidden {
		t.Fatalf("stranger probe expected 403, got %d", stranger.Code)
	}
	if !strings.HasPrefix(stranger.Header().Get("X-Reason"), "restricted") {
		t.Fatalf("expected restricted X-Reason, got %q", stranger.Header().Get("X-Reason"))
	}
	if cnt, _ := blobs.Stats(); cnt != 0 {
		t.Fatalf("probe must not store blobs, got %d", cnt)
	}
}

func TestBlobStoreAtomicVerifyAndGC(t *testing.T) {
	dir := t.TempDir()
	bs, err := openBlobStore(dir, 1024, 4096, 3600)
	if err != nil {
		t.Fatal(err)
	}
	defer bs.Close()

	payload := []byte("encrypted-ciphertext-payload")
	hash := sha256Hex(payload)

	// Reject mismatched SHA-256
	if err := bs.PutAtomic("0000000000000000000000000000000000000000000000000000000000000000", payload, 3600, "abc"); err == nil {
		t.Fatal("expected sha256 mismatch error")
	}

	// Accept valid blob and read it back
	if err := bs.PutAtomic(hash, payload, 3600, "abc"); err != nil {
		t.Fatalf("PutAtomic failed: %v", err)
	}
	cnt, bytesUsed := bs.Stats()
	if cnt != 1 || bytesUsed != int64(len(payload)) {
		t.Fatalf("unexpected stats: cnt=%d bytes=%d", cnt, bytesUsed)
	}

	// Delete works cleanly
	if err := bs.Delete(hash); err != nil {
		t.Fatalf("Delete failed: %v", err)
	}
	cnt, bytesUsed = bs.Stats()
	if cnt != 0 || bytesUsed != 0 {
		t.Fatalf("expected empty store after delete, got cnt=%d bytes=%d", cnt, bytesUsed)
	}
}

func TestDisabledBlossomRoutesReturn404(t *testing.T) {
	ownerSK := nostr.Generate()
	ownerPK := nostr.GetPublicKey(ownerSK)
	cfg := testConfig(t, ownerPK.Hex())
	handler, _, _, _, cleanup, err := buildServer(cfg)
	if err != nil {
		t.Fatalf("buildServer: %v", err)
	}
	defer cleanup()

	cases := []struct {
		method string
		path   string
		body   string
	}{
		{http.MethodPut, "/mirror", `{"url":"http://127.0.0.1:1/bomb"}`},
		{http.MethodPut, "//mirror", `{"url":"http://127.0.0.1:1/bomb"}`},
		{http.MethodPut, "/./MIRROR", `{"url":"http://127.0.0.1:1/bomb"}`},
		{http.MethodPost, "/mirror/", `{"url":"http://127.0.0.1:1/bomb"}`},
		{http.MethodGet, "/list/" + ownerPK.Hex(), ""},
		{http.MethodGet, "/list", ""},
		{http.MethodPut, "/media", "ignored"},
		{http.MethodPut, "/report", "ignored"},
		{http.MethodGet, "/blob/mirror", ""},
		{http.MethodGet, "/blob/list/" + ownerPK.Hex(), ""},
		{http.MethodPut, "/blob/" + strings.Repeat("a", 64), "nope"},
	}
	for _, tc := range cases {
		req := httptest.NewRequest(tc.method, tc.path, strings.NewReader(tc.body))
		rec := httptest.NewRecorder()
		handler.ServeHTTP(rec, req)
		if rec.Code != http.StatusNotFound {
			t.Fatalf("%s %s expected 404, got %d (%s)", tc.method, tc.path, rec.Code, rec.Body.String())
		}
	}
}

func TestBlobPrefixServesUploadedBlobDirectly(t *testing.T) {
	ownerSK := nostr.Generate()
	ownerPK := nostr.GetPublicKey(ownerSK)
	cfg := testConfig(t, ownerPK.Hex())
	handler, _, _, _, cleanup, err := buildServer(cfg)
	if err != nil {
		t.Fatalf("buildServer: %v", err)
	}
	defer cleanup()

	payload := []byte("encrypted-page-bytes-for-direct-fly-serving")
	hash := sha256Hex(payload)
	put := httptest.NewRequest(http.MethodPut, "/upload", bytes.NewReader(payload))
	put.Header.Set("Content-Length", strconv.Itoa(len(payload)))
	put.Header.Set("Content-Type", "application/octet-stream")
	put.Header.Set("Authorization", signedAuthHeader(t, ownerSK, "upload", "", hash, 120))
	putRec := httptest.NewRecorder()
	handler.ServeHTTP(putRec, put)
	if putRec.Code != http.StatusOK {
		t.Fatalf("upload expected 200, got %d: %s", putRec.Code, putRec.Body.String())
	}

	get := httptest.NewRequest(http.MethodGet, "/blob/"+hash, nil)
	getRec := httptest.NewRecorder()
	handler.ServeHTTP(getRec, get)
	if getRec.Code != http.StatusOK {
		t.Fatalf("GET /blob/%s expected 200, got %d: %s", hash, getRec.Code, getRec.Body.String())
	}
	if !bytes.Equal(getRec.Body.Bytes(), payload) {
		t.Fatalf("GET /blob/%s payload mismatch", hash)
	}
	if got := getRec.Header().Get("Content-Disposition"); got != "attachment" {
		t.Fatalf("expected Content-Disposition=attachment, got %q", got)
	}
	if got := getRec.Header().Get("Access-Control-Allow-Origin"); got != "*" {
		t.Fatalf("expected Access-Control-Allow-Origin=*, got %q", got)
	}
}

func TestRelayOnCountRequiresAuthAndAllowlist(t *testing.T) {
	ownerSK := nostr.Generate()
	ownerPK := nostr.GetPublicKey(ownerSK)
	strangerSK := nostr.Generate()

	ts := httptest.NewUnstartedServer(nil)
	cfg := testConfig(t, ownerPK.Hex())
	cfg.RelayDomain = ts.Listener.Addr().String()
	handler, evDB, _, _, cleanup, err := buildServer(cfg)
	if err != nil {
		t.Fatalf("buildServer: %v", err)
	}
	defer cleanup()
	ts.Config.Handler = handler
	ts.Start()
	defer ts.Close()

	// Seed one event so an authorized COUNT has something to count.
	seed := nostr.Event{
		Kind:      1059,
		CreatedAt: nostr.Now(),
		Content:   "ciphertext",
	}
	if err := seed.Sign(ownerSK); err != nil {
		t.Fatal(err)
	}
	if err := evDB.SaveEvent(seed); err != nil {
		t.Fatal(err)
	}

	wsURL := "ws" + strings.TrimPrefix(ts.URL, "http")

	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()

	// 1. Unauthenticated COUNT must be rejected with auth-required notice and return 0.
	unauthNotices := make(chan string, 4)
	unauthRelay, err := nostr.RelayConnect(ctx, wsURL, nostr.RelayOptions{
		NoticeHandler: func(_ *nostr.Relay, notice string) {
			unauthNotices <- notice
		},
	})
	if err != nil {
		t.Fatalf("unauth connect: %v", err)
	}
	defer unauthRelay.Close()
	if cnt, _, err := unauthRelay.Count(ctx, nostr.Filter{Kinds: []nostr.Kind{1059}}, nostr.SubscriptionOptions{}); err == nil {
		if cnt != 0 {
			t.Fatalf("expected unauthenticated COUNT=0, got %d", cnt)
		}
		select {
		case notice := <-unauthNotices:
			if !strings.Contains(strings.ToLower(notice), "auth-required") {
				t.Fatalf("expected auth-required notice, got %q", notice)
			}
		case <-time.After(1 * time.Second):
			t.Fatal("expected auth-required notice for unauthenticated COUNT")
		}
	} else if !strings.Contains(strings.ToLower(err.Error()), "auth-required") {
		t.Fatalf("expected auth-required error, got %v", err)
	}

	// 2. Authenticated stranger (not allowlisted) must be rejected with restricted.
	strangerNotices := make(chan string, 4)
	strangerRelay, err := nostr.RelayConnect(ctx, wsURL, nostr.RelayOptions{
		NoticeHandler: func(_ *nostr.Relay, notice string) {
			strangerNotices <- notice
		},
	})
	if err != nil {
		t.Fatalf("stranger connect: %v", err)
	}
	defer strangerRelay.Close()
	// First COUNT triggers khatru.RequestAuth(ctx) so the server sends an AUTH challenge.
	_, _, _ = strangerRelay.Count(ctx, nostr.Filter{Kinds: []nostr.Kind{1059}}, nostr.SubscriptionOptions{})
	select {
	case <-strangerNotices:
	case <-time.After(1 * time.Second):
	}
	if err := strangerRelay.Auth(ctx, func(_ context.Context, evt *nostr.Event) error {
		return evt.Sign(strangerSK)
	}); err != nil {
		t.Fatalf("stranger NIP-42 auth failed: %v", err)
	}
	if cnt, _, err := strangerRelay.Count(ctx, nostr.Filter{Kinds: []nostr.Kind{1059}}, nostr.SubscriptionOptions{}); err == nil {
		if cnt != 0 {
			t.Fatalf("expected stranger COUNT=0, got %d", cnt)
		}
		select {
		case notice := <-strangerNotices:
			if !strings.Contains(strings.ToLower(notice), "restricted") {
				t.Fatalf("expected restricted notice for stranger, got %q", notice)
			}
		case <-time.After(1 * time.Second):
			t.Fatal("expected restricted notice for stranger COUNT")
		}
	} else if !strings.Contains(strings.ToLower(err.Error()), "restricted") {
		t.Fatalf("expected restricted error for stranger, got %v", err)
	}

	// 3. Allowlisted owner succeeds and observes the seeded event count.
	ownerRelay, err := nostr.RelayConnect(ctx, wsURL, nostr.RelayOptions{})
	if err != nil {
		t.Fatalf("owner connect: %v", err)
	}
	defer ownerRelay.Close()
	_, _, _ = ownerRelay.Count(ctx, nostr.Filter{Kinds: []nostr.Kind{1059}}, nostr.SubscriptionOptions{})
	if err := ownerRelay.Auth(ctx, func(_ context.Context, evt *nostr.Event) error {
		return evt.Sign(ownerSK)
	}); err != nil {
		t.Fatalf("owner NIP-42 auth failed: %v", err)
	}
	cnt, _, err := ownerRelay.Count(ctx, nostr.Filter{Kinds: []nostr.Kind{1059}}, nostr.SubscriptionOptions{})
	if err != nil {
		t.Fatalf("owner COUNT failed: %v", err)
	}
	if cnt != 1 {
		t.Fatalf("expected owner COUNT=1, got %d", cnt)
	}
}
