# Syke Open Wire Protocol (`syke.protocol.v2`)

> **License:** This version of the specification (`syke.protocol.v2`, own-device trust as specified here) is dedicated to the public domain under **CC0-1.0**. Any client, relay, viewer or independent service may implement it without sharing AGPL-3.0 source code. Future protocol extensions are not pre-licensed by this dedication, and per CC0-1.0 §4(a) no patent rights are waived or licensed.

---

## 1. Design Principles

1. **Symmetric Peer Machines (No Always-On Primary):** Every machine runs its own Syke with its own `syke.db` and `MEMEX.md`. Databases are never merged. Machines coordinate asynchronously through a blind encrypted drop-box so any combination of machines can sleep or shut down at any time.
2. **Outbound HTTPS / WebSocket Only (Port 443):** Zero inbound ports, zero SSH requirement and zero VPN requirement across macOS, Linux, Windows and mobile browsers.
3. **Blind Relays & Lockers:** Relays and blob stores see only ciphertext. Sleeping devices transmit zero bytes; waking devices run strict Pass-0 control reconciliation and Pass-1 `validate-on-dequeue` before acting on any message.
4. **Swappable, Self-Hostable Relays:** Any Nostr (`NIP-17/44/59`, `NIP-42`) + Blossom (`BUD-01/02`) server implementing this contract can be swapped in one command (`syke setup relay use <url>`). Note that `relay.mysyke.com` enforces an owner-pubkey allowlist (not an open anonymous public relay); self-host your own relay using [`deploy/relay/README.md`](../deploy/relay/README.md).
5. **A2A v1.0 Agent Seam:** Peer task messages use A2A v1.0 JSON-RPC shapes (`message/send`, `TaskStatusUpdateEvent`, `Task`, `tasks/steer`) inside the encrypted envelope so a person's own devices (`own_device` trust) share one wire contract.

---

## 2. Key Hierarchy & Co-Admin Authority

- **`owner_nsec` / `owner_npub`:** Root secp256k1 identity generated on the user's first machine (`~/.syke/network/keys/owner.nsec`, mode `0600`). Signs device delegation certs (`own_device`), owner roster events (`kind:30078`, `d=syke-roster`), relay allowlist updates (`kind:30000`, `d=syke-allowlist`) and revocation certificates.
- **Co-admin peer machines (optional):** Trusted peer machines may receive the owner key over SAS-verified encrypted pairing (`syke peers pair` + `syke peers join`) so either machine can pair a new device, publish a roster update or revoke a lost device while the other machine is powered off.
- **Non-admin clients (hardcoded boundary):** Browsers, phones and tablets (`browser`, `ipad`, `iphone`, `ios`, `android`, `macintel`) **never** receive `owner_nsec` even if requested.
- **`device_nsec` / `device_npub`:** Per-device revocable key (`~/.syke/network/keys/device.nsec`) paired with an owner-signed `own_device` delegation certificate. Lost or compromised devices are revoked individually without resetting the root identity.
- **`K_blob`:** Fresh random 256-bit `AES-256-GCM` key generated per encrypted HTML page or overflow payload blob. Never sent to any relay or HTTP server.

---

## 3. Device Pairing (`sp2_` Invite & `kind:21059` Handshake)

### Compact Binary Invite (`sp2_<base64url>`)

Short-lived pairing invites encode into a compact binary v2 payload prefixed with `sp2_` so phone cameras scan QR codes reliably in a single frame:

```text
Offset  Size   Field
0       1      Version byte (0x02)
1       1      Flags bitmask:
                 0x01 = host_pubkey equals owner_pubkey (omit host_pubkey)
                 0x02 = default relay URLs (omit relay_ws & relay_http)
                 0x04 = allow_coadmin (always 0 for browser/phone invites)
2       4      expires_at (uint32 big-endian Unix seconds; default TTL = 300s)
6       8      Random 8-byte pairing nonce
14      32     owner_pubkey (32-byte x-only hex decoded)
[46]    [32]   host_pubkey (present only when flags & 0x01 == 0)
...     1+N    host_name (1-byte length + UTF-8 bytes, max 64 bytes)
[...]   1+W    relay_ws  (1-byte length + UTF-8 bytes, max 255; omitted if flags & 0x02)
[...]   1+H    relay_http (1-byte length + UTF-8 bytes, max 255; omitted if flags & 0x02)
```

- **Phone / browser QR URL:** `https://view.mysyke.com/?p=sp2_<base64url>` (viewers also accept `#pair=sp2_<base64url>`). Using `?p=` allows 1-scan mobile Home Screen handoff before the viewer scrubs the invite from the URL bar once pairing starts.
- **Machine CLI pairing:** `syke peers pair` displays the `sp2_...` code; the joining machine runs `syke peers join <sp2_...>`.

### Handshake Flow (`kind:21059` + NIP-44 v2)

1. **SAS Calculation:** Both host and joiner independently derive a 6-digit Short Authentication String (SAS) formatted as `NNN-NNN`:
   ```text
   sas_num = int.from_bytes(
       SHA256("syke-sas-v1|" + owner_pubkey_hex.lower() + "|" + joiner_pubkey_hex.lower() + "|" + nonce)[:4],
       "big",
   ) % 1_000_000
   ```
2. **Joiner `pair_request`:** Joiner encrypts JSON `{type: "pair_request", nonce, device_name, device_os, device_pubkey, request_coadmin}` with NIP-44 v2 to `owner_pubkey` and publishes an ephemeral `kind:21059` event tagged `["p", owner_pubkey]` and `["p", host_pubkey]` (re-broadcast every 3s until approved or expired).
3. **Human SAS Verification:** Host decrypts `pair_request`, computes the same 6-digit SAS and requires explicit human confirmation that both screens match.
4. **Host Approval & Allowlist Update:** On confirmation, the host:
   - Signs an `own_device` delegation cert for the joiner.
   - Publishes an owner-signed `kind:30000` (`d="syke-allowlist"`) event listing all active device pubkeys so the relay allows the new device immediately.
   - Publishes an owner-signed replaceable `kind:30078` (`d="syke-roster"`) event incrementing `roster_seq`.
   - Replies via NIP-44 v2 encrypted `kind:21059` (`type: "pair_approved"`) carrying `nonce`, `owner_pubkey`, `host_pubkey`, `host_name`, `host_cert_json`, `device_cert_json`, `roster_event_json`, `relay_url`, `relay_ws`, `is_admin`, and (only when `allow_coadmin`, `request_coadmin`, and non-browser/non-mobile OS all hold) `owner_secret_hex`.
   - Gossips `peer/roster` to existing peers and backfills saved `page/card` envelopes to the newly paired device.

---

## 4. Binary Encrypted Blob Framing (`syke-blob-v1`)

Encrypted Blossom blobs share one framing format across Python (`cryptography`) and browser WebCrypto:

```text
Offset  Size   Field
0       1      Version byte (0x01)
1       12     Random 96-bit AES-GCM nonce
13      N      AES-256-GCM ciphertext + 16-byte authentication tag
```

- **AAD (Additional Authenticated Data):** literal ASCII bytes `b"syke-blob-v1"`
- **Decrypted payload:** UTF-8 JSON envelope:
  ```json
  {
    "v": 1,
    "kind": "html_page",
    "title": "Human-readable title",
    "mime": "text/html; charset=utf-8",
    "encoding": "gzip+base64",
    "created_at": 1797120000,
    "source_machine": "machine-a",
    "source_ref": "machine-a://report.html",
    "body": "<base64 payload>"
  }
  ```
- **Integrity check:** Clients verify `SHA-256(raw_blob_bytes) == expected_blob_hash` before decryption.
- **HTTP Upload / Delete Auth (`BUD-01/02` + `kind:24242`):** Requests carry `Authorization: Nostr <base64(event)>` signed by an allowlisted key (or owner key for public snapshots) with a strict `<= 300s` client expiration (`<= 360s` server cap, `±300s` clock skew) and matching `t` (`upload` / `delete` / `public` / `public_delete`) plus `x` (SHA-256) and/or `slug` tags. Blob retention (`3600s` to `90d`) is passed separately via the `X-Syke-TTL` header.

---

## 5. Owner Control Plane (Pass-0 Reconciliation)

Before processing any inbox gift wrap, every waking device fetches and verifies owner-signed replaceable control events (`kind:30078`, `authors=[owner_npub]`) which are exempt from relay event garbage collection:

1. **Authoritative Roster (`d="syke-roster"`):** Contains `{v: 2, roster_seq, devices: {...}, revoked: {...}}`. Applied monotonically (`incoming.roster_seq >= local.roster_seq`) so a 3rd device paired on Machine A is automatically discovered by Machine B on wake.
2. **Revocation Certificates (`role="revocation"`):** Owner-signed proof revoking `revoked_pubkey`. Revoked keys are added to the local deny set before any Pass-1 inbox message is decrypted or dispatched.

---

## 6. Gift-Wrapped Device Envelopes (`syke.protocol.v2`)

Machine-to-machine and browser-to-machine envelopes ride inside `NIP-59` gift wraps (`kind:1059`) containing an unsigned `kind:14` JSON rumor:

```json
{
  "proto": "syke.protocol.v2",
  "type": "peer/card | peer/note | peer/ping | peer/pong | page/card | page/delete | peer/roster | device/revoke | task/request | task/update | task/result | task/cancel | task/steer | thread/sync_req | thread/sync_res | control/action | control/result",
  "id": "<uuidv7>",
  "sent_at": 1797120000,
  "ttl_s": 86400,
  "hop_count": 1,
  "visited_pubkeys": ["<sender_hex>"],
  "device_cert": "<owner-signed own_device event JSON>",
  "payload": {}
}
```

### Message Types (17 Canonical Types)

| Type | Purpose & Payload Highlights |
|---|---|
| `peer/card` | Capability & presence advertisement (`name`, `os`, `origin_seq`, `capabilities`, `active_projects` excluding `local_only` Spaces, `online_at`). |
| `peer/note` | Strictly 1-hop first-party local summary (`origin_device == sender`, `hop_count == 1`, `no_rebroadcast: true`, `topic`, `summary`, `evidence_refs`). Stored in partitioned read-only peer state (`peer_state.sqlite` + `~/.syke/mesh/peers/`), never written into `control/records/` or merged into `syke.db` (Anti-Echo Invariant). Excludes `local_only` Space content. |
| `peer/ping` / `peer/pong` | Live awake/RTT probe (`ping_id`, `name`, `os`, `capabilities`, `online_at`). |
| `page/card` | Cross-device saved HTML page reference (`card_id`, monotonic `page_rev`, `title`, `source_machine`, `source_ref`, `sha256`, `relay_url`, `key_b64url`, `cached`, `expires_at`). |
| `page/delete` | Cross-device page deletion tombstone (`{card_id, sha256}`), removing matching synced cards and local pins. |
| `peer/roster` / `device/revoke` | Gossiped copies of owner-signed `kind:30078` roster or revocation proofs. |
| `task/request` | A2A v1.0 `message/send` remote ask (`id`, `params.message.parts`, optional `context_id`/`thread_id`, `thinking_level`, bounded `conversation`, `page_context: {page_id, title, source_machine, source_ref}`). |
| `task/update` | A2A v1.0 `TaskStatusUpdateEvent` (`submitted` / `working` / `completed` / `failed` / `canceled` / `idle`). Sent immediately (<1s) on claim and coalesced during streaming with monotonic `seq`, `offset`, `delta`, capped `partial_text` fallback, `context_id`, and steer acknowledgement fields (`steered`, `steer_missed`, optional `steer_id`). Never leaks raw tool args or chain-of-thought. |
| `task/result` | A2A v1.0 `Task` result carrying `ok`, `answer`, `error`, `machine`, `metadata` and `task.artifacts`. |
| `task/cancel` | Best-effort cancellation for an in-flight `task_id` / `request_id`. |
| `task/steer` | Mid-flight A2A `tasks/steer` (`context_id`/`thread_id`, optional `request_id`, `steer_id`, `message`, `mode: "steer" \| "follow_up"`). Injects steering or follow-up into an active turn; silently refuses `local_only` Space threads. If the active turn ended before arrival, the host emits a `task/update` with `steer_missed: true, steered: false` so the sender can promote it cleanly to a fresh `task/request`. |
| `thread/sync_req` | Request thread list and/or catch-up messages (`{sync_id, thread_id, after_seq, limit (1..100), include_latest}`). Registers the verified requester as a remote subscriber on that thread for proactive updates. |
| `thread/sync_res` | Sanitized thread state (`{ok, sync_id, machine, threads?, thread_id?, thread?, latest_thread_id?, messages, workers, proposals, error?}`). Sent on-demand (`ttl_s = 300`) and pushed proactively (`ttl_s = 3600`) to active non-revoked remote subscribers on worker/proposal updates. Strictly enforces the `local_only` Space wall. |
| `control/action` | **Direct 1-hop ONLY** (`hop_count == 1`, zero foreign `visited_pubkeys`, `ttl_s = 120`) runtime control decision (`{proposal_id, decision: "approve" \| "reject" \| "oauth_input", api_key?, oauth_code?}`). Optional `api_key` and `oauth_code` ride strictly inside NIP-59 ciphertext and are never logged, persisted to proposals, or echoed in errors. Refuses revoked devices and `local_only` Space threads. |
| `control/result` | Runtime control outcome (`{proposal_id, thread_id, ok, status, machine, proposal, error?}`, `ttl_s = 300`, `hop_count = 1`) carrying the sanitized updated proposal state. |

### Capability Advertisement (`peer/card` & `peer/pong`)

Current Syke peers advertise their wire capabilities in `payload.capabilities`:

```json
{
  "protocol": "syke.protocol.v2",
  "a2a": "1.0",
  "remote_ask": true,
  "pages": true,
  "steer": true,
  "threads": true,
  "streaming": true,
  "runtime_control": true
}
```

### Payload Overflow (`_blob_ref`)

Because `NIP-44` caps message plaintext well below large answers or thread snapshots, any envelope payload exceeding `24 KiB` is encrypted as a standard `syke-blob-v1` Blossom blob and replaced inline with:

```json
{
  "_blob_ref": {
    "sha256": "<64-hex>",
    "relay_url": "https://relay.mysyke.com",
    "key_b64url": "<32-byte-base64url>",
    "bytes": 41280
  }
}
```

Receivers verify the outer envelope first, then fetch, SHA-256 verify and decrypt `_blob_ref` before dispatch.

### Mandatory `validate-on-dequeue` Rules

Every receiver enforces all checks before acting on a dequeued envelope:

1. Supported protocol (`syke.protocol.v2`, plus `syke.protocol.v1` compatibility shim) and known message type.
2. Valid `device_cert` chained to `owner_npub` and NOT in the Pass-0 revoked set.
3. Owner signature verification on `device/revoke` and `peer/roster`.
4. Outer `event.id` and inner `envelope.id` replay caches not previously processed.
5. Wall-clock freshness (`sent_at <= now + 300` and `now <= sent_at + ttl_s`).
6. Strict hop & anti-echo gates:
   - `task/request`: `hop_count <= 2` and non-cyclic `visited_pubkeys` (receiver not already in `visited_pubkeys`).
   - `peer/note`: strict `hop_count == 1`, `origin_device == sender_pubkey`, and `no_rebroadcast != false`.
   - `control/action`: strict **1-hop ONLY** (`hop_count == 1` and zero foreign `visited_pubkeys` — never forwarded across hops).
7. Paginated catch-up uses a 54-hour lookback (accounting for `NIP-59`'s `-48h` outer timestamp fuzz) and advances `last_sync_ts` only to `fetch_started_ts` after clean `EOSE`.

---

## 7. Viewer Link Formats & Verifiable Static PWA

### Own-Device Key-Free Page Link

```text
https://view.mysyke.com/#page=<page_id>
```

- Contains **no decryption key** — safe for agent logs, chat transcripts and bookmarks.
- Only paired devices holding the corresponding `page/card` in encrypted local storage can unlock the blob. Re-saving an edited source file preserves `<page_id>` and increments `page_rev`.

### Private Friend Link (Client-Only `#fragment`)

```text
https://view.mysyke.com/#b=<sha256_hex>&r=<relay_host>&k=<base64url_32byte_key>
```

- Everything after `#` is never sent in HTTP `GET` requests.
- The static viewer stores `{b, r, k}` in tab-scoped `sessionStorage` keyed by `b`, scrubs `k` from the address bar via `history.replaceState`, downloads `https://<r>/blob/<b>`, verifies SHA-256, decrypts in WebCrypto and renders inside an isolated sandbox iframe (`sandbox="allow-scripts"`, no `allow-same-origin`, byte-0 `connect-src 'none'` CSP).
- Friend Link mode strictly hides paired pages, peer rosters and Ask Syke controls.

### Verifiable Static Build & PWA Self-Update

When deployed, the static viewer (`viewer/`) publishes:

- `<meta name="syke-build" content="<full_commit_sha>" />` embedded in `index.html` and linked directly to the public source tree for that commit.
- Cache-busted module URLs (`./app.js?v=<short_sha>` and `./peer_client.js?v=<short_sha>`).
- `./version.json` containing the deployed build SHA.

On boot and focus, the viewer checks `./version.json?t=<ms>` (`cache: "no-store"`). When a newer build is detected, standalone Home Screen PWAs either auto-reload cleanly when idle or show an update pill (alongside a manual `↻` reload button) that triggers a cache-busted reload (`?_v=<tag>`) and strips `_v` immediately after boot.
