// Real browser Nostr NIP-42 + NIP-44/59 client + IndexedDB key store for paired iPad/browser viewer.
import {
  bytesToHex,
  finalizeEvent,
  generateSecretKey,
  getPublicKey,
  hexToBytes,
  nip44,
  nip59,
  verifyEvent,
} from "./vendor/nostr-tools.bundle.mjs";

const DB_NAME = "syke_device_v1";
const STORE_NAME = "kv";
const PAIR_EVENT_KIND = 21059;
const PROTOCOL_V2 = "syke.protocol.v2";
const PROTOCOL_V1 = "syke.protocol.v1";
const MAX_FUTURE_SKEW_S = 300;
const MAX_SEEN_IDS = 2000;

const LEGACY_TYPE_MAP = {
  page_card: "page/card",
  memex_delta: "peer/note",
  remote_ask: "task/request",
  remote_ask_chunk: "task/update",
  remote_ask_result: "task/result",
  device_revoke: "device/revoke",
};

export function canonicalMessageType(rawType) {
  return LEGACY_TYPE_MAP[rawType] || rawType;
}

// --- IndexedDB Storage (survives standalone PWA restarts; isolated from null-origin iframe) ---

function openDb() {
  return new Promise((resolve, reject) => {
    const req = indexedDB.open(DB_NAME, 1);
    req.onupgradeneeded = () => {
      if (!req.result.objectStoreNames.contains(STORE_NAME)) {
        req.result.createObjectStore(STORE_NAME);
      }
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

export async function idbGet(key) {
  const db = await openDb();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(STORE_NAME, "readonly");
    const req = tx.objectStore(STORE_NAME).get(key);
    req.onsuccess = () => resolve(req.result ?? null);
    req.onerror = () => reject(req.error);
  });
}

export async function idbSet(key, val) {
  const db = await openDb();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(STORE_NAME, "readwrite");
    tx.objectStore(STORE_NAME).put(val, key);
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error);
  });
}

export async function idbClearAll() {
  const db = await openDb();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(STORE_NAME, "readwrite");
    tx.objectStore(STORE_NAME).clear();
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error);
  });
}

export async function requestPersistentStorage() {
  try {
    if (navigator.storage && typeof navigator.storage.persist === "function") {
      return await navigator.storage.persist();
    }
  } catch {}
  return false;
}

export async function loadSeenIds() {
  const list = (await idbGet("seen_envelope_ids")) || [];
  return new Set(Array.isArray(list) ? list : []);
}

export async function saveSeenIds(seenSet) {
  const arr = Array.from(seenSet).slice(-MAX_SEEN_IDS);
  await idbSet("seen_envelope_ids", arr);
}

export async function loadRevokedPubkeys() {
  const list = (await idbGet("revoked_pubkeys")) || [];
  return new Set(Array.isArray(list) ? list.map((p) => String(p).toLowerCase()) : []);
}

export async function saveRevokedPubkeys(revokedSet) {
  await idbSet("revoked_pubkeys", Array.from(revokedSet));
}

// --- Pairing Invite Decoding & Deterministic 6-Digit Safety Code (matches Python syke/net/pairing.py) ---

function b64urlDecodeUtf8(str) {
  let s = str.replace(/-/g, "+").replace(/_/g, "/");
  while (s.length % 4 !== 0) s += "=";
  const bin = atob(s);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return new TextDecoder().decode(bytes);
}

export function decodePairingCode(code) {
  let clean = (code || "").trim();
  if (clean.startsWith("syke-pair-")) clean = clean.slice("syke-pair-".length);
  const data = JSON.parse(b64urlDecodeUtf8(clean));
  if (!data || data.v !== 1) throw new Error("Unsupported pairing code");
  return {
    ownerPubkey: String(data.o).toLowerCase(),
    hostPubkey: String(data.h).toLowerCase(),
    hostName: String(data.n || "syke-host"),
    relayWs: String(data.w),
    relayHttp: String(data.r),
    nonce: String(data.x),
    expiresAt: Number(data.e),
  };
}

export async function computeSafetyCode(ownerPubkey, joinerPubkey, nonce) {
  const raw = new TextEncoder().encode(
    `syke-sas-v1|${ownerPubkey.toLowerCase()}|${joinerPubkey.toLowerCase()}|${nonce}`
  );
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", raw));
  const val =
    ((digest[0] << 24) | (digest[1] << 16) | (digest[2] << 8) | digest[3]) >>> 0;
  const s = String(val % 1_000_000).padStart(6, "0");
  return `${s.slice(0, 3)}-${s.slice(3)}`;
}

// --- Lightweight NIP-42 WebSocket Relay Session ---

export class BrowserRelaySocket {
  constructor(relayWsUrl, secretKeyBytes) {
    this.url = relayWsUrl;
    this.sk = secretKeyBytes;
    this.pk = getPublicKey(secretKeyBytes);
    this.ws = null;
    this.authed = false;
    this.handlers = new Set();
    this._authEventId = null;
    this._subs = new Map();
    this._pendingEvents = new Map();
    this._connecting = null;
  }

  connect(timeoutMs = 6000) {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      return Promise.resolve(this);
    }
    if (this._connecting) return this._connecting;

    this._connecting = new Promise((resolve, reject) => {
      const ws = new WebSocket(this.url);
      this.ws = ws;
      this.authed = false;
      this._authEventId = null;

      const timer = setTimeout(() => {
        this._connecting = null;
        try {
          ws.close();
        } catch {}
        reject(new Error(`Timed out connecting to ${this.url}`));
      }, timeoutMs);

      ws.onopen = () => {
        clearTimeout(timer);
        this._connecting = null;
        resolve(this);
      };
      ws.onerror = () => {
        clearTimeout(timer);
        this._connecting = null;
        reject(new Error(`WebSocket connection failed (${this.url})`));
      };
      ws.onclose = () => {
        if (this.ws === ws) {
          this.ws = null;
          this.authed = false;
          this._authEventId = null;
        }
      };
      ws.onmessage = (ev) => {
        let msg;
        try {
          msg = JSON.parse(ev.data);
        } catch {
          return;
        }
        if (!Array.isArray(msg)) return;
        const [kind, ...rest] = msg;

        if (kind === "AUTH" && typeof rest[0] === "string") {
          const authEvt = finalizeEvent(
            {
              kind: 22242,
              created_at: Math.floor(Date.now() / 1000),
              tags: [
                ["relay", this.url],
                ["challenge", rest[0]],
              ],
              content: "",
            },
            this.sk
          );
          this._authEventId = authEvt.id;
          ws.send(JSON.stringify(["AUTH", authEvt]));
          return;
        }

        if (kind === "OK" && typeof rest[0] === "string") {
          const [evtId, ok, reason] = rest;
          if (evtId === this._authEventId) {
            if (ok) {
              this.authed = true;
              // Replay active subscriptions and any events deferred by auth-required
              for (const [subId, filter] of this._subs.entries()) {
                if (ws.readyState === WebSocket.OPEN) {
                  ws.send(JSON.stringify(["REQ", subId, filter]));
                }
              }
              for (const pendingEvt of this._pendingEvents.values()) {
                if (ws.readyState === WebSocket.OPEN) {
                  ws.send(JSON.stringify(["EVENT", pendingEvt]));
                }
              }
            }
            return;
          }
          if (ok) {
            this._pendingEvents.delete(evtId);
          } else if (!String(reason || "").toLowerCase().includes("auth-required")) {
            this._pendingEvents.delete(evtId);
          }
        }

        for (const fn of this.handlers) {
          try {
            fn(msg);
          } catch {}
        }
      };
    });
    return this._connecting;
  }

  async ensureConnected(timeoutMs = 6000) {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) return this;
    await this.connect(timeoutMs);
    for (const [subId, filter] of this._subs.entries()) {
      if (this.ws && this.ws.readyState === WebSocket.OPEN) {
        this.ws.send(JSON.stringify(["REQ", subId, filter]));
      }
    }
    return this;
  }

  onMessage(fn) {
    this.handlers.add(fn);
    return () => this.handlers.delete(fn);
  }

  sendEvent(event) {
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) {
      throw new Error("Relay socket not open");
    }
    if (event && event.id) {
      this._pendingEvents.set(event.id, event);
    }
    this.ws.send(JSON.stringify(["EVENT", event]));
  }

  subscribe(subId, filter) {
    this._subs.set(subId, filter);
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) {
      throw new Error("Relay socket not open");
    }
    this.ws.send(JSON.stringify(["REQ", subId, filter]));
  }

  close() {
    this._subs.clear();
    this._pendingEvents.clear();
    this.authed = false;
    try {
      if (this.ws) this.ws.close();
    } catch {}
    this.ws = null;
  }
}

// --- Browser Pairing Flow (`#pair=...`) ---

export async function startBrowserPairing(inviteCode, onSafetyCodeReady) {
  const inv = decodePairingCode(inviteCode);
  if (Date.now() / 1000 > inv.expiresAt) {
    throw new Error("Pairing link expired — run `syke pair --browser` again on your Mac.");
  }
  await requestPersistentStorage();
  const sk = generateSecretKey();
  const pk = getPublicKey(sk);
  const sas = await computeSafetyCode(inv.ownerPubkey, pk, inv.nonce);
  if (onSafetyCodeReady) onSafetyCodeReady({ sas, hostName: inv.hostName, relayWs: inv.relayWs });

  const sock = new BrowserRelaySocket(inv.relayWs, sk);
  await sock.connect();

  const deviceName = /iPad/.test(navigator.userAgent)
    ? "iPad"
    : /iPhone/.test(navigator.userAgent)
      ? "iPhone"
      : "Browser";
  const convKey = nip44.v2.utils.getConversationKey(sk, inv.ownerPubkey);
  const reqBody = JSON.stringify({
    type: "pair_request",
    nonce: inv.nonce,
    device_name: deviceName,
    device_os: "browser",
    device_pubkey: pk,
    request_coadmin: false,
  });
  const encReq = nip44.v2.encrypt(reqBody, convKey);
  const reqEvt = finalizeEvent(
    {
      kind: PAIR_EVENT_KIND,
      created_at: Math.floor(Date.now() / 1000),
      tags: [
        ["p", inv.ownerPubkey],
        ["p", inv.hostPubkey],
      ],
      content: encReq,
    },
    sk
  );

  return new Promise((resolve, reject) => {
    const deadlineMs = Math.max(5000, inv.expiresAt * 1000 - Date.now());
    const timer = setTimeout(() => {
      sock.close();
      reject(new Error("Timed out waiting for approval on your Mac."));
    }, deadlineMs);

    sock.onMessage(async (msg) => {
      if (msg[0] !== "EVENT" || !msg[2]) return;
      const evt = msg[2];
      if (evt.kind !== PAIR_EVENT_KIND || evt.pubkey !== inv.ownerPubkey) return;
      if (!verifyEvent(evt)) return;
      try {
        const plain = nip44.v2.decrypt(evt.content, convKey);
        const body = JSON.parse(plain);
        if (body.type !== "pair_approved" || body.nonce !== inv.nonce) return;

        // Verify signed own_device cert from owner
        const certEvt = JSON.parse(body.device_cert_json);
        if (!verifyEvent(certEvt) || certEvt.pubkey !== inv.ownerPubkey) {
          throw new Error("Invalid owner signature on own_device cert");
        }
        const paired = {
          skHex: bytesToHex(sk),
          devicePubkey: pk,
          deviceName,
          ownerPubkey: inv.ownerPubkey,
          hostPubkey: inv.hostPubkey,
          hostName: inv.hostName,
          relayWs: body.relay_ws || inv.relayWs,
          relayHttp: body.relay_url || inv.relayHttp,
          deviceCertJson: body.device_cert_json,
          pairedAt: Math.floor(Date.now() / 1000),
        };
        await idbSet("paired_device", paired);
        clearTimeout(timer);
        sock.close();
        resolve(paired);
      } catch {}
    });

    sock.subscribe("pair-wait", { kinds: [PAIR_EVENT_KIND], "#p": [pk], limit: 10 });
    sock.sendEvent(reqEvt);
  });
}

// --- Paired Pages & Remote E2EE Talk to Syke ---

export async function loadPairedDevice() {
  return await idbGet("paired_device");
}

export async function loadCachedCards() {
  const now = Math.floor(Date.now() / 1000);
  const cards = (await idbGet("shelf_cards")) || [];
  return cards.filter((c) => !c.expires_at || Number(c.expires_at) > now);
}

export async function saveCachedCards(cards) {
  await idbSet("shelf_cards", cards);
}

export function wrapAndSendEnvelope(sock, paired, receiverPubkey, msgType, payload, ttlS = 3600) {
  const sk = hexToBytes(paired.skHex);
  const envId = crypto.randomUUID ? crypto.randomUUID() : String(Date.now());
  const canonType = canonicalMessageType(msgType);
  const envelope = {
    proto: PROTOCOL_V2,
    type: canonType,
    id: envId,
    sent_at: Math.floor(Date.now() / 1000),
    ttl_s: ttlS,
    hop_count: 1,
    device_cert: paired.deviceCertJson,
    payload,
  };
  const rumor = {
    kind: 14,
    created_at: Math.floor(Date.now() / 1000),
    tags: [],
    content: JSON.stringify(envelope),
  };
  const gw = nip59.wrapEvent(rumor, sk, receiverPubkey);
  sock.sendEvent(gw);
  return envId;
}

export function unwrapGiftWrapEvent(paired, event) {
  const sk = hexToBytes(paired.skHex);
  const unwrapped = nip59.unwrapEvent(event, sk);
  const env = JSON.parse(unwrapped.content);
  if (!env || (env.proto !== PROTOCOL_V2 && env.proto !== PROTOCOL_V1)) return null;
  return { senderPubkey: unwrapped.pubkey, envelope: env };
}

export function verifyOwnerRevocationCert(ownerPubkey, certJson) {
  try {
    if (typeof certJson !== "string" || !certJson) return null;
    const evt = JSON.parse(certJson);
    if (!verifyEvent(evt)) return null;
    if (evt.kind !== 30078) return null;
    if (String(evt.pubkey || "").toLowerCase() !== String(ownerPubkey || "").toLowerCase()) {
      return null;
    }
    const claims = JSON.parse(evt.content);
    if (!claims || claims.role !== "revocation" || !claims.revoked_pubkey) return null;
    return String(claims.revoked_pubkey).toLowerCase();
  } catch {
    return null;
  }
}

export function verifyOwnerRosterEvent(ownerPubkey, evtOrJson) {
  try {
    const evt = typeof evtOrJson === "string" ? JSON.parse(evtOrJson) : evtOrJson;
    if (!evt || !verifyEvent(evt) || evt.kind !== 30078) return null;
    if (String(evt.pubkey || "").toLowerCase() !== String(ownerPubkey || "").toLowerCase()) {
      return null;
    }
    const claims = JSON.parse(evt.content);
    if (!claims || claims.v !== 2 || typeof claims.roster_seq !== "number") return null;
    return claims;
  } catch {
    return null;
  }
}

export function verifyEnvelopeCert(paired, senderPubkey, envelope, revokedPubkeys = null) {
  try {
    if (!envelope || typeof envelope !== "object") return false;
    const senderLc = String(senderPubkey || "").toLowerCase();
    const ownerLc = String(paired.ownerPubkey || "").toLowerCase();
    if (revokedPubkeys && revokedPubkeys.has(senderLc)) return false;

    // Enforce TTL freshness & future-skew limits (blocks stale sleep replays)
    const now = Math.floor(Date.now() / 1000);
    const sentAt = Number(envelope.sent_at);
    const ttlS = Number(envelope.ttl_s);
    if (!Number.isFinite(sentAt) || !Number.isFinite(ttlS) || ttlS <= 0) return false;
    if (sentAt > now + MAX_FUTURE_SKEW_S) return false;
    if (now > sentAt + ttlS) return false;

    if (senderLc === ownerLc && !envelope.device_cert) {
      return true;
    }
    if (typeof envelope.device_cert !== "string") return false;
    const certEvt = JSON.parse(envelope.device_cert);
    if (!verifyEvent(certEvt)) return false;
    if (String(certEvt.pubkey || "").toLowerCase() !== ownerLc) {
      return false;
    }
    const body = JSON.parse(certEvt.content);
    if (body.role !== "own_device") return false;
    const devPk = String(body.device_pubkey || "").toLowerCase();
    if (revokedPubkeys && revokedPubkeys.has(devPk)) return false;
    return devPk === senderLc;
  } catch {
    return false;
  }
}
