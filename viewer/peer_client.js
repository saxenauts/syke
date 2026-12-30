// Syke Browser Peer Client — NIP-42 + NIP-44/59 E2EE transport & IndexedDB state.
// Zero runtime CDNs. Keys never leave this device's IndexedDB.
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
const MAX_ASK_THREAD = 60;
const MAX_ASK_THREADS = 24;
const PAGE_REF_RE =
  /(?:https?:\/\/[^\s"'<>()[\]#]+\/(?:index\.html)?|https?:\/\/[^\s"'<>()[\]#/]+|(?:^|[\s([`"':<]))#page=([0-9a-fA-F]{12,64})\b/gi;

const LEGACY_TYPE_MAP = {
  page_card: "page/card",
  memex_delta: "peer/note",
  remote_ask: "task/request",
  remote_ask_chunk: "task/update",
  remote_ask_result: "task/result",
  device_revoke: "device/revoke",
};

export const VALID_V2_TYPES = new Set([
  "page/card",
  "page/delete",
  "peer/card",
  "peer/note",
  "peer/ping",
  "peer/pong",
  "peer/roster",
  "task/request",
  "task/update",
  "task/result",
  "task/cancel",
  "task/steer",
  "thread/sync_req",
  "thread/sync_res",
  "control/action",
  "control/result",
  "device/revoke",
]);

export function canonicalMessageType(rawType) {
  return LEGACY_TYPE_MAP[rawType] || rawType;
}

export function isAcceptedMessageType(rawType) {
  return VALID_V2_TYPES.has(canonicalMessageType(rawType));
}

export function parsePeerCapabilities(rawCaps) {
  if (!rawCaps || typeof rawCaps !== "object") return {};
  const caps = { ...rawCaps };
  if ("runtime_control" in caps) {
    caps.runtime_control = Boolean(caps.runtime_control);
  }
  return caps;
}

const PROPOSAL_PARAM_KEYS = [
  "provider",
  "model",
  "thinking_level",
  "base_url",
  "api",
  "target_version",
  "config_key",
  "config_value",
  "previous_value",
];
const PROPOSAL_STATUSES = new Set([
  "pending",
  "applying",
  "awaiting_oauth",
  "applied",
  "rejected",
  "failed",
  "expired",
]);
const PROPOSAL_TERMINAL_STATUSES = new Set(["applied", "rejected", "failed", "expired"]);
const PROPOSAL_PEER_PUBKEY_RE = /^[0-9a-f]{64}$/;
const MAX_THREAD_PROPOSALS = 20;

function sanitizeProposalPeerPubkey(rawPk) {
  const clean = String(rawPk || "").trim().toLowerCase();
  return PROPOSAL_PEER_PUBKEY_RE.test(clean) ? clean : "";
}

function sanitizeProposalHttpUrl(rawUrl) {
  const trimmed = String(rawUrl || "").trim();
  if (!trimmed || !/^https?:\/\//i.test(trimmed)) return "";
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol === "https:" || parsed.protocol === "http:") {
      return parsed.href.slice(0, 2000);
    }
  } catch {}
  return "";
}

export function sanitizeRuntimeProposal(raw, fallbackThreadId = "") {
  if (!raw || typeof raw !== "object") return null;
  const id = String(raw.id || raw.proposal_id || "").trim();
  if (!id) return null;
  const rawParams = raw.params && typeof raw.params === "object" ? raw.params : {};
  const params = {};
  for (const key of PROPOSAL_PARAM_KEYS) {
    const val = rawParams[key];
    params[key] = typeof val === "string" ? val.trim().slice(0, 300) : "";
  }
  const rawStatus = String(raw.status || "pending").trim().toLowerCase();
  const status = PROPOSAL_STATUSES.has(rawStatus) ? rawStatus : "pending";
  const createdAt = Number(raw.created_at);
  const updatedAt = Number(raw.updated_at);
  const expiresAt = Number(raw.expires_at);
  const peerPubkey = sanitizeProposalPeerPubkey(raw.peer_pubkey);
  const normalized = {
    id: id.slice(0, 128),
    thread_id: String(raw.thread_id || fallbackThreadId || "").trim().slice(0, 128),
    action: String(raw.action || "").trim().slice(0, 64),
    title: String(raw.title || "").trim().slice(0, 200),
    params,
    needs_api_key: Boolean(raw.needs_api_key),
    status,
    result_message: String(raw.result_message || "").trim().slice(0, 500),
    oauth_url: sanitizeProposalHttpUrl(raw.oauth_url),
    oauth_code: String(raw.oauth_code || "").trim().slice(0, 128),
    oauth_instructions: String(raw.oauth_instructions || "").trim().slice(0, 500),
    oauth_needs_input: Boolean(raw.oauth_needs_input),
    oauth_input_prompt: String(raw.oauth_input_prompt || "").trim().slice(0, 200),
    origin_machine: String(raw.origin_machine || "").trim().slice(0, 120),
    created_at: Number.isFinite(createdAt) ? createdAt : 0,
    updated_at: Number.isFinite(updatedAt) ? updatedAt : 0,
    expires_at: Number.isFinite(expiresAt) ? expiresAt : 0,
  };
  if (peerPubkey) {
    normalized.peer_pubkey = peerPubkey;
  }
  return normalized;
}

export function mergeRuntimeProposals(existingList, incomingList, maxItems = MAX_THREAD_PROPOSALS) {
  const byId = new Map();
  const ingest = (item) => {
    const norm = sanitizeRuntimeProposal(item);
    if (!norm) return;
    const prev = byId.get(norm.id);
    if (!prev) {
      byId.set(norm.id, norm);
      return;
    }
    const prevTerminal = PROPOSAL_TERMINAL_STATUSES.has(prev.status);
    const nextTerminal = PROPOSAL_TERMINAL_STATUSES.has(norm.status);
    if (prevTerminal && !nextTerminal && norm.updated_at <= prev.updated_at) {
      return;
    }
    if (
      prev.updated_at > 0 &&
      norm.updated_at > 0 &&
      norm.updated_at < prev.updated_at &&
      !nextTerminal
    ) {
      return;
    }
    const mergedParams = {};
    for (const key of PROPOSAL_PARAM_KEYS) {
      mergedParams[key] = norm.params[key] || prev.params[key] || "";
    }
    const mergedPeerPubkey = norm.peer_pubkey || prev.peer_pubkey || "";
    const merged = {
      ...prev,
      ...norm,
      thread_id: norm.thread_id || prev.thread_id,
      action: norm.action || prev.action,
      title: norm.title || prev.title,
      params: mergedParams,
      origin_machine: norm.origin_machine || prev.origin_machine,
      created_at: norm.created_at || prev.created_at,
      updated_at: Math.max(prev.updated_at || 0, norm.updated_at || 0),
      expires_at: norm.expires_at || prev.expires_at,
    };
    if (mergedPeerPubkey) {
      merged.peer_pubkey = mergedPeerPubkey;
    } else {
      delete merged.peer_pubkey;
    }
    byId.set(norm.id, merged);
  };
  for (const item of existingList || []) ingest(item);
  for (const item of incomingList || []) ingest(item);
  return Array.from(byId.values())
    .sort((a, b) => a.created_at - b.created_at || a.id.localeCompare(b.id))
    .slice(-Math.max(1, maxItems));
}

export function sanitizeRuntimeProposals(rawList, fallbackThreadId = "") {
  if (!Array.isArray(rawList)) return [];
  const cleaned = [];
  for (const item of rawList) {
    const norm = sanitizeRuntimeProposal(item, fallbackThreadId);
    if (norm) cleaned.push(norm);
  }
  return mergeRuntimeProposals([], cleaned);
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

export async function loadPeerRoster() {
  const raw = await idbGet("peer_roster");
  if (raw && typeof raw === "object" && raw.devices && typeof raw.devices === "object") {
    const devices = {};
    for (const [pk, info] of Object.entries(raw.devices)) {
      if (!info || typeof info !== "object") continue;
      const caps = parsePeerCapabilities(info.capabilities);
      devices[pk] = { ...info, capabilities: caps };
    }
    return {
      rosterSeq: Number(raw.rosterSeq || 0),
      devices,
    };
  }
  return { rosterSeq: 0, devices: {} };
}

export async function savePeerRoster(roster) {
  await idbSet("peer_roster", {
    rosterSeq: Number(roster.rosterSeq || 0),
    devices: roster.devices || {},
  });
}

export function generateThreadId() {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return `thr-${crypto.randomUUID()}`;
  }
  return `thr-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

export function threadKeyForPeer(peerKey) {
  const clean = String(peerKey || "").trim().toLowerCase();
  if (!clean || clean === "auto") return "auto";
  return clean.startsWith("peer:") ? clean : `peer:${clean}`;
}

export function createEmptyThread(stickyPeerPubkey = null, idFactory = generateThreadId) {
  const sticky = stickyPeerPubkey ? String(stickyPeerPubkey).trim().toLowerCase() : null;
  return {
    threadId: idFactory(),
    stickyPeerPubkey: sticky || null,
    messages: [],
    proposals: [],
    remoteThreads: [],
    remoteWorkers: [],
    syncedAt: 0,
    updatedAt: Math.floor(Date.now() / 1000),
  };
}

export function migrateLegacyAskThread(legacyList, idFactory = generateThreadId) {
  const nowSec = Math.floor(Date.now() / 1000);
  const list = Array.isArray(legacyList) ? legacyList.filter((m) => m && typeof m === "object") : [];
  const threadId = idFactory();
  let stickyPeerPubkey = null;
  for (let i = list.length - 1; i >= 0; i -= 1) {
    const m = list[i];
    if (m.role === "syke" && m.targetPubkey) {
      stickyPeerPubkey = String(m.targetPubkey).trim().toLowerCase();
      break;
    }
  }
  const messages = list.slice(-MAX_ASK_THREAD).map((m) => ({
    ...m,
    threadId: typeof m.threadId === "string" && m.threadId.trim() ? m.threadId.trim() : threadId,
  }));
  const lastTs = messages.length ? Number(messages[messages.length - 1].ts || nowSec) : nowSec;
  return {
    version: 2,
    activeKey: "auto",
    threads: {
      auto: {
        threadId,
        stickyPeerPubkey,
        messages,
        proposals: [],
        updatedAt: lastTs || nowSec,
      },
    },
  };
}

export function normalizeAskThreadsState(raw, idFactory = generateThreadId) {
  const nowSec = Math.floor(Date.now() / 1000);
  if (!raw || typeof raw !== "object" || !raw.threads || typeof raw.threads !== "object") {
    return migrateLegacyAskThread([], idFactory);
  }
  const normalizedThreads = {};
  for (const [rawKey, val] of Object.entries(raw.threads)) {
    if (!val || typeof val !== "object") continue;
    const key = threadKeyForPeer(rawKey);
    const tid =
      typeof val.threadId === "string" && val.threadId.trim() ? val.threadId.trim() : idFactory();
    const defaultSticky = key.startsWith("peer:") ? key.slice(5) : null;
    const sticky =
      typeof val.stickyPeerPubkey === "string" && val.stickyPeerPubkey.trim()
        ? val.stickyPeerPubkey.trim().toLowerCase()
        : defaultSticky;
    const rawMsgs = Array.isArray(val.messages)
      ? val.messages.filter((m) => m && typeof m === "object")
      : [];
    const messages = rawMsgs.slice(-MAX_ASK_THREAD).map((m) => ({
      ...m,
      threadId: typeof m.threadId === "string" && m.threadId.trim() ? m.threadId.trim() : tid,
    }));
    const rawRemoteThreads = Array.isArray(val.remoteThreads)
      ? val.remoteThreads
          .filter((rt) => rt && typeof rt === "object" && typeof rt.id === "string" && rt.id.trim())
          .slice(0, MAX_ASK_THREADS)
          .map((rt) => {
            const rtid = String(rt.id).trim();
            return {
              id: rtid,
              title: String(rt.title || "").trim().slice(0, 120),
              space_id: String(rt.space_id || "").trim().toLowerCase(),
              status: String(rt.status || "idle"),
              updated_at: Number(rt.updated_at || 0),
              last_preview: String(rt.last_preview || "").trim().slice(0, 180),
              machine: String(rt.machine || ""),
              active: Boolean(rt.active || rt.status === "working"),
              proposals: Array.isArray(rt.proposals)
                ? sanitizeRuntimeProposals(rt.proposals, rtid)
                : [],
            };
          })
      : [];
    const rawProposals = Array.isArray(val.proposals)
      ? sanitizeRuntimeProposals(val.proposals, tid)
      : [];
    const rawRemoteWorkers = Array.isArray(val.remoteWorkers)
      ? val.remoteWorkers
          .filter(
            (w) => w && typeof w === "object" && typeof w.worker_id === "string" && w.worker_id.trim()
          )
          .slice(-20)
          .map((w) => ({
            worker_id: String(w.worker_id).trim(),
            thread_id: String(w.thread_id || "").trim(),
            kind: String(w.kind || "local"),
            label: String(w.label || "").trim().slice(0, 120),
            target_peer: String(w.target_peer || "").trim().slice(0, 80),
            status: String(w.status || "running"),
            status_message: String(w.status_message || "").trim().slice(0, 200),
            summary: String(w.summary || "").trim().slice(0, 300),
            error: String(w.error || "").trim().slice(0, 200),
            created_at: Number(w.created_at || 0),
            updated_at: Number(w.updated_at || 0),
          }))
      : [];
    normalizedThreads[key] = {
      threadId: tid,
      stickyPeerPubkey: sticky || null,
      messages,
      proposals: rawProposals,
      remoteThreads: rawRemoteThreads,
      remoteWorkers: rawRemoteWorkers,
      selectedRemoteThreadId:
        typeof val.selectedRemoteThreadId === "string" && val.selectedRemoteThreadId.trim()
          ? val.selectedRemoteThreadId.trim()
          : null,
      syncedAt: Number(val.syncedAt || 0),
      updatedAt: Number(val.updatedAt || nowSec),
    };
  }
  if (!normalizedThreads.auto) {
    normalizedThreads.auto = createEmptyThread(null, idFactory);
  }
  const rawActive = threadKeyForPeer(raw.activeKey || "auto");
  const activeKey = normalizedThreads[rawActive] ? rawActive : "auto";
  return {
    version: 2,
    activeKey,
    threads: normalizedThreads,
  };
}

export async function loadAskThreads() {
  const storedV2 = await idbGet("ask_threads_v2");
  if (storedV2 && typeof storedV2 === "object" && storedV2.version === 2 && storedV2.threads) {
    return normalizeAskThreadsState(storedV2);
  }
  const legacy = await idbGet("ask_thread");
  const migrated = migrateLegacyAskThread(legacy);
  if (Array.isArray(legacy) && legacy.length > 0) {
    await saveAskThreads(migrated);
  }
  return migrated;
}

export async function saveAskThreads(state) {
  const norm = normalizeAskThreadsState(state);
  const entries = Object.entries(norm.threads);
  if (entries.length > MAX_ASK_THREADS) {
    const pinned = new Set(["auto", norm.activeKey]);
    const kept = {};
    for (const k of pinned) {
      if (norm.threads[k]) kept[k] = norm.threads[k];
    }
    const rest = entries
      .filter(([k]) => !pinned.has(k))
      .sort((a, b) => Number(b[1].updatedAt || 0) - Number(a[1].updatedAt || 0));
    for (const [k, v] of rest) {
      if (Object.keys(kept).length >= MAX_ASK_THREADS) break;
      kept[k] = v;
    }
    norm.threads = kept;
  }
  await idbSet("ask_threads_v2", norm);
}

export async function loadAskThread() {
  const state = await loadAskThreads();
  return (state.threads && state.threads.auto && state.threads.auto.messages) || [];
}

export async function saveAskThread(items) {
  const state = await loadAskThreads();
  const auto = state.threads.auto || createEmptyThread(null);
  const trimmed = Array.isArray(items) ? items.slice(-MAX_ASK_THREAD) : [];
  auto.messages = trimmed;
  auto.updatedAt = Math.floor(Date.now() / 1000);
  state.threads.auto = auto;
  await saveAskThreads(state);
}

export function extractPageRefsFromText(text) {
  const raw = String(text || "");
  if (!raw || !raw.includes("#page=")) return [];
  const seen = new Set();
  const out = [];
  PAGE_REF_RE.lastIndex = 0;
  let match;
  while ((match = PAGE_REF_RE.exec(raw)) !== null) {
    const id = String(match[1] || "").toLowerCase();
    if (id && !seen.has(id)) {
      seen.add(id);
      out.push(id);
    }
  }
  return out;
}

export async function loadLastPageId() {
  const id = await idbGet("last_page_id");
  return typeof id === "string" && id.trim() ? id.trim() : null;
}

export async function saveLastPageId(pageId) {
  await idbSet("last_page_id", pageId || "");
}

// --- Card Deduplication & Legacy Storage Migration ---

export function cardKey(card) {
  const cid = String((card && (card.card_id || card.id)) || "").trim();
  if (cid) return cid;
  const sha = String((card && card.sha256) || "").trim().toLowerCase();
  return sha ? sha.slice(0, 12) : "";
}

export function mergeSavedPages(existingCards, incomingCard) {
  const now = Math.floor(Date.now() / 1000);
  const byKey = new Map();
  for (const c of existingCards || []) {
    if (!c || (c.expires_at && Number(c.expires_at) <= now)) continue;
    const k = cardKey(c);
    if (!k) continue;
    byKey.set(k, c);
  }
  if (incomingCard && (!incomingCard.expires_at || Number(incomingCard.expires_at) > now)) {
    const k = cardKey(incomingCard);
    if (k) {
      const prev = byKey.get(k);
      const prevRev = Number((prev && prev.page_rev) || 0);
      const nextRev = Number(incomingCard.page_rev || 0);
      const prevTs = Number((prev && prev._ts) || 0);
      const nextTs = Number(incomingCard._ts || now);
      if (!prev || nextRev > prevRev || (nextRev === prevRev && nextTs >= prevTs)) {
        byKey.set(k, { ...incomingCard, card_id: k, _ts: nextTs });
      }
    }
  }
  const merged = Array.from(byKey.values());
  merged.sort((a, b) => Number(b._ts || b.expires_at || 0) - Number(a._ts || a.expires_at || 0));
  return merged;
}

export async function loadCachedCards() {
  const now = Math.floor(Date.now() / 1000);
  const cards = await idbGet("saved_pages");
  const list = Array.isArray(cards) ? cards : [];
  let deduped = [];
  for (const c of list) {
    if (!c || (c.expires_at && Number(c.expires_at) <= now)) continue;
    deduped = mergeSavedPages(deduped, c);
  }
  return deduped;
}

export async function saveCachedCards(cards) {
  await idbSet("saved_pages", Array.isArray(cards) ? cards : []);
}

// --- Compact Binary v2 Pairing Invite (`sp2_...`) & 6-Digit Safety Code ---

const INVITE_PREFIX = "sp2_";
const DEFAULT_RELAY_WS = "wss://relay.mysyke.com";
const DEFAULT_RELAY_HTTP = "https://relay.mysyke.com";
const FLAG_SAME_HOST = 0x01;
const FLAG_DEFAULT_RELAY = 0x02;

function b64urlDecodeBytes(str) {
  let s = str.replace(/-/g, "+").replace(/_/g, "/");
  while (s.length % 4 !== 0) s += "=";
  const bin = atob(s);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return bytes;
}

export function extractInviteCodeFromInput(rawInput) {
  const raw = String(rawInput || "").trim();
  if (!raw) return "";
  try {
    if (/^https?:\/\//i.test(raw)) {
      const u = new URL(raw);
      const qp = (u.searchParams.get("p") || u.searchParams.get("pair") || "").trim();
      if (qp) return qp;
    }
  } catch {}
  const hashIdx = raw.indexOf("#");
  if (hashIdx >= 0) {
    const frag = raw.slice(hashIdx + 1).replace(/^\//, "");
    const params = new URLSearchParams(frag);
    const p = (params.get("pair") || params.get("p") || "").trim();
    if (p) return p;
  }
  const match = raw.match(/sp2_[A-Za-z0-9_-]+/);
  return match ? match[0] : raw;
}

export function decodePairingCode(code) {
  const clean = extractInviteCodeFromInput(code);
  if (!clean.startsWith(INVITE_PREFIX)) {
    throw new Error(
      "Invalid pairing code — open Pair device in Syke on your computer (or run syke peers pair --browser) to create a fresh link."
    );
  }
  const buf = b64urlDecodeBytes(clean.slice(INVITE_PREFIX.length));
  if (buf.length < 47 || buf[0] !== 2) {
    throw new Error("Unsupported or incomplete pairing code");
  }
  const view = new DataView(buf.buffer, buf.byteOffset, buf.byteLength);
  const dec = new TextDecoder();
  const flags = buf[1];
  const expiresAt = view.getUint32(2, false);
  const nonce = bytesToHex(buf.slice(6, 14));
  const ownerPubkey = bytesToHex(buf.slice(14, 46));
  let pos = 46;
  let hostPubkey = ownerPubkey;
  if (!(flags & FLAG_SAME_HOST)) {
    if (buf.length < pos + 32) throw new Error("Incomplete pairing code");
    hostPubkey = bytesToHex(buf.slice(pos, pos + 32));
    pos += 32;
  }
  if (buf.length < pos + 1) throw new Error("Incomplete pairing code");
  const nameLen = buf[pos++];
  const hostName = dec.decode(buf.slice(pos, pos + nameLen)) || "syke-host";
  pos += nameLen;

  let relayWs = DEFAULT_RELAY_WS;
  let relayHttp = DEFAULT_RELAY_HTTP;
  if (!(flags & FLAG_DEFAULT_RELAY)) {
    const wsLen = buf[pos++];
    relayWs = dec.decode(buf.slice(pos, pos + wsLen));
    pos += wsLen;
    const httpLen = buf[pos++];
    relayHttp = dec.decode(buf.slice(pos, pos + httpLen));
  }
  return {
    ownerPubkey: ownerPubkey.toLowerCase(),
    hostPubkey: hostPubkey.toLowerCase(),
    hostName,
    relayWs,
    relayHttp,
    nonce: nonce.toLowerCase(),
    expiresAt,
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

// --- Resilient NIP-42 WebSocket Relay Session ---

export class BrowserRelaySocket {
  constructor(relayWsUrl, secretKeyBytes, { autoReconnect = true } = {}) {
    this.url = relayWsUrl;
    this.sk = secretKeyBytes;
    this.pk = getPublicKey(secretKeyBytes);
    this.ws = null;
    this.authed = false;
    this.autoReconnect = autoReconnect;
    this.handlers = new Set();
    this.statusHandlers = new Set();
    this._authEventIds = new Set();
    this._inflightChallenges = new Set();
    this._authedChallenge = null;
    this._subs = new Map();
    this._pendingEvents = new Map(); // id -> { event, ts }
    this._connecting = null;
    this._closedExplicitly = false;
    this._reconnectTimer = null;
    this._reconnectDelayMs = 2000;
    this._keepaliveTimer = null;
    this.lastActivityMs = Date.now();
  }

  _prunePendingEvents() {
    const cutoff = Date.now() - 60_000;
    for (const [id, rec] of this._pendingEvents.entries()) {
      if (!rec || rec.ts < cutoff) this._pendingEvents.delete(id);
    }
    while (this._pendingEvents.size > 100) {
      const oldestKey = this._pendingEvents.keys().next().value;
      if (!oldestKey) break;
      this._pendingEvents.delete(oldestKey);
    }
  }

  _emitStatus(status) {
    for (const fn of this.statusHandlers) {
      try {
        fn(status);
      } catch {}
    }
  }

  onStatusChange(fn) {
    this.statusHandlers.add(fn);
    return () => this.statusHandlers.delete(fn);
  }

  _scheduleReconnect() {
    if (!this.autoReconnect || this._closedExplicitly || this._reconnectTimer) return;
    const delay = this._reconnectDelayMs;
    this._reconnectDelayMs = Math.min(30000, this._reconnectDelayMs * 2);
    this._reconnectTimer = setTimeout(() => {
      this._reconnectTimer = null;
      if (this._closedExplicitly) return;
      this.ensureConnected().catch(() => {
        this._scheduleReconnect();
      });
    }, delay);
  }

  _startKeepalive() {
    if (this._keepaliveTimer || !this.autoReconnect) return;
    this._keepaliveTimer = setInterval(() => {
      if (this._closedExplicitly) return;
      if (!this.ws || this.ws.readyState !== WebSocket.OPEN) {
        this.ensureConnected().catch(() => {});
      }
    }, 45000);
  }

  connect(timeoutMs = 6000) {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      return Promise.resolve(this);
    }
    if (this._connecting) return this._connecting;

    this._closedExplicitly = false;
    this._emitStatus("connecting");
    this._connecting = new Promise((resolve, reject) => {
      const ws = new WebSocket(this.url);
      this.ws = ws;
      this.authed = false;
      this._authEventIds.clear();
      this._inflightChallenges.clear();
      this._authedChallenge = null;

      const timer = setTimeout(() => {
        this._connecting = null;
        try {
          ws.close();
        } catch {}
        this._emitStatus("offline");
        reject(new Error(`Timed out connecting to ${this.url}`));
      }, timeoutMs);

      ws.onopen = () => {
        clearTimeout(timer);
        this._connecting = null;
        if (this._closedExplicitly || this.ws !== ws) {
          try {
            ws.close();
          } catch {}
          reject(new Error("Relay socket closed during handshake"));
          return;
        }
        this._reconnectDelayMs = 2000;
        this.lastActivityMs = Date.now();
        this._startKeepalive();
        this._emitStatus("connected");
        resolve(this);
      };
      ws.onerror = () => {
        clearTimeout(timer);
        this._connecting = null;
        this._emitStatus("offline");
        reject(new Error(`WebSocket connection failed (${this.url})`));
      };
      ws.onclose = () => {
        if (this.ws === ws) {
          this.ws = null;
          this.authed = false;
          this._authEventIds.clear();
          this._inflightChallenges.clear();
          this._authedChallenge = null;
          this._emitStatus("offline");
          this._scheduleReconnect();
        }
      };
      ws.onmessage = (ev) => {
        this.lastActivityMs = Date.now();
        let msg;
        try {
          msg = JSON.parse(ev.data);
        } catch {
          return;
        }
        if (!Array.isArray(msg)) return;
        const [kind, ...rest] = msg;

        if (kind === "AUTH" && typeof rest[0] === "string") {
          const challenge = rest[0];
          if (this._authedChallenge === challenge || this._inflightChallenges.has(challenge)) {
            return;
          }
          this._inflightChallenges.add(challenge);
          const authEvt = finalizeEvent(
            {
              kind: 22242,
              created_at: Math.floor(Date.now() / 1000),
              tags: [
                ["relay", this.url],
                ["challenge", challenge],
              ],
              content: "",
            },
            this.sk
          );
          this._authEventIds.add(authEvt.id);
          ws.send(JSON.stringify(["AUTH", authEvt]));
          return;
        }

        if (kind === "OK" && typeof rest[0] === "string") {
          const [evtId, ok, reason] = rest;
          if (this._authEventIds.has(evtId)) {
            this._authEventIds.delete(evtId);
            if (ok) {
              const wasAuthed = this.authed;
              this.authed = true;
              const lastCh = Array.from(this._inflightChallenges).pop() || null;
              if (lastCh) this._authedChallenge = lastCh;
              this._inflightChallenges.clear();
              if (!wasAuthed) {
                this._prunePendingEvents();
                for (const [subId, filter] of this._subs.entries()) {
                  if (ws.readyState === WebSocket.OPEN) {
                    ws.send(JSON.stringify(["REQ", subId, filter]));
                  }
                }
                for (const rec of this._pendingEvents.values()) {
                  if (ws.readyState === WebSocket.OPEN && rec && rec.event) {
                    ws.send(JSON.stringify(["EVENT", rec.event]));
                  }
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
    return this;
  }

  async reconnectNow(timeoutMs = 6000) {
    // Force-tear down any stale/zombie socket (common on iOS PWAs after backgrounding)
    if (this._reconnectTimer) {
      clearTimeout(this._reconnectTimer);
      this._reconnectTimer = null;
    }
    const oldWs = this.ws;
    this.ws = null;
    this._connecting = null;
    this.authed = false;
    this._authEventIds.clear();
    this._inflightChallenges.clear();
    this._authedChallenge = null;
    if (oldWs) {
      try {
        oldWs.onopen = null;
        oldWs.onerror = null;
        oldWs.onclose = null;
        oldWs.onmessage = null;
        oldWs.close();
      } catch {}
    }
    await this.connect(timeoutMs);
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
    this._prunePendingEvents();
    if (event && event.id) {
      this._pendingEvents.set(event.id, { event, ts: Date.now() });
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
    this._closedExplicitly = true;
    this._connecting = null;
    if (this._reconnectTimer) {
      clearTimeout(this._reconnectTimer);
      this._reconnectTimer = null;
    }
    if (this._keepaliveTimer) {
      clearInterval(this._keepaliveTimer);
      this._keepaliveTimer = null;
    }
    this._subs.clear();
    this._pendingEvents.clear();
    this._authEventIds.clear();
    this._inflightChallenges.clear();
    this._authedChallenge = null;
    this.authed = false;
    try {
      if (this.ws) this.ws.close();
    } catch {}
    this.ws = null;
  }
}

// --- Browser Pairing Flow (`#pair=...`) ---

export function detectBrowserDeviceName(nav = typeof navigator !== "undefined" ? navigator : null) {
  const ua = String((nav && nav.userAgent) || "");
  const platform = String((nav && nav.platform) || "");
  const maxTouchPoints = Number((nav && nav.maxTouchPoints) || 0);

  const isIPad = /iPad/.test(ua) || (platform === "MacIntel" && maxTouchPoints > 1);
  if (isIPad) return "iPad";
  if (/iPhone|iPod/.test(ua)) return "iPhone";
  if (/Android/i.test(ua)) {
    return /Mobile/i.test(ua) ? "Android" : "Android Tablet";
  }

  let osLabel = "";
  if (/Macintosh|Mac OS X|MacIntel/i.test(ua) || /Mac/i.test(platform)) {
    osLabel = "Mac";
  } else if (/Windows|Win32|Win64/i.test(ua) || /Win/i.test(platform)) {
    osLabel = "Windows";
  } else if (/CrOS/i.test(ua)) {
    osLabel = "Chromebook";
  } else if (/Linux|X11/i.test(ua) || /Linux/i.test(platform)) {
    osLabel = "Linux";
  }

  let isArcCss = false;
  try {
    if (
      typeof getComputedStyle === "function" &&
      typeof document !== "undefined" &&
      document.documentElement
    ) {
      isArcCss = Boolean(
        getComputedStyle(document.documentElement).getPropertyValue("--arc-palette-title").trim()
      );
    }
  } catch {}

  let browserLabel = "Browser";
  if (/\bArc\//i.test(ua) || isArcCss) {
    browserLabel = "Arc";
  } else if (/\bEdg(?:A|iOS)?\//i.test(ua)) {
    browserLabel = "Edge";
  } else if (/\b(?:OPR|Opera)\//i.test(ua)) {
    browserLabel = "Opera";
  } else if (/\bVivaldi\//i.test(ua)) {
    browserLabel = "Vivaldi";
  } else if ((nav && nav.brave && typeof nav.brave.isBrave === "function") || /\bBrave\//i.test(ua)) {
    browserLabel = "Brave";
  } else if (/\bFirefox\//i.test(ua)) {
    browserLabel = "Firefox";
  } else if (/\b(?:Chrome|CriOS|Chromium)\//i.test(ua)) {
    browserLabel = "Chrome";
  } else if (/\bSafari\//i.test(ua)) {
    browserLabel = "Safari";
  }

  return osLabel ? `${browserLabel} · ${osLabel}` : browserLabel;
}

function makePairingAbortError() {
  const err = new Error("Pairing cancelled");
  err.name = "AbortError";
  return err;
}

export async function startBrowserPairing(inviteCode, onSafetyCodeReady, { signal } = {}) {
  if (signal && signal.aborted) {
    throw makePairingAbortError();
  }
  const inv = decodePairingCode(inviteCode);
  if (Date.now() / 1000 > inv.expiresAt) {
    throw new Error(
      "Pairing code expired — open Pair device in Syke on your computer (or run syke peers pair --browser) for a fresh code."
    );
  }
  await requestPersistentStorage();
  if (signal && signal.aborted) {
    throw makePairingAbortError();
  }
  const sk = generateSecretKey();
  const pk = getPublicKey(sk);
  const sas = await computeSafetyCode(inv.ownerPubkey, pk, inv.nonce);
  if (signal && signal.aborted) {
    throw makePairingAbortError();
  }
  if (onSafetyCodeReady) onSafetyCodeReady({ sas, hostName: inv.hostName, relayWs: inv.relayWs });

  const sock = new BrowserRelaySocket(inv.relayWs, sk, { autoReconnect: false });
  const abortConnect = () => {
    sock.close();
  };
  if (signal) {
    signal.addEventListener("abort", abortConnect, { once: true });
  }
  try {
    await sock.connect();
  } catch (err) {
    if (signal && signal.aborted) {
      throw makePairingAbortError();
    }
    throw err;
  } finally {
    if (signal) {
      try {
        signal.removeEventListener("abort", abortConnect);
      } catch {}
    }
  }
  if (signal && signal.aborted) {
    sock.close();
    throw makePairingAbortError();
  }

  const deviceName = detectBrowserDeviceName();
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
    let resendTimer = null;
    let settled = false;
    const onAbort = () => {
      if (settled) return;
      settled = true;
      cleanup();
      reject(makePairingAbortError());
    };
    const cleanup = () => {
      clearTimeout(timer);
      if (resendTimer !== null) {
        clearInterval(resendTimer);
        resendTimer = null;
      }
      if (signal) {
        try {
          signal.removeEventListener("abort", onAbort);
        } catch {}
      }
      sock.close();
    };
    const timer = setTimeout(() => {
      if (settled) return;
      settled = true;
      cleanup();
      reject(new Error("Timed out waiting for approval on your paired machine."));
    }, deadlineMs);

    if (signal) {
      if (signal.aborted) {
        onAbort();
        return;
      }
      signal.addEventListener("abort", onAbort, { once: true });
    }

    sock.onMessage(async (msg) => {
      if (settled || msg[0] !== "EVENT" || !msg[2]) return;
      const evt = msg[2];
      if (evt.kind !== PAIR_EVENT_KIND || evt.pubkey !== inv.ownerPubkey) return;
      if (!verifyEvent(evt)) return;
      let body;
      try {
        const plain = nip44.v2.decrypt(evt.content, convKey);
        body = JSON.parse(plain);
      } catch {
        return;
      }
      if (!body || body.type !== "pair_approved" || body.nonce !== inv.nonce) return;

      try {
        const certEvt = JSON.parse(body.device_cert_json);
        if (
          !verifyEvent(certEvt) ||
          certEvt.kind !== 30078 ||
          String(certEvt.pubkey || "").toLowerCase() !== inv.ownerPubkey
        ) {
          throw new Error("Invalid owner signature on device certificate");
        }
        const certClaims = JSON.parse(certEvt.content);
        if (
          !certClaims ||
          certClaims.role !== "own_device" ||
          String(certClaims.device_pubkey || "").toLowerCase() !== pk
        ) {
          throw new Error("Device certificate does not match this browser's key");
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
          inviteNonce: inv.nonce,
          pairedAt: Math.floor(Date.now() / 1000),
        };
        if (settled) return;
        await idbSet("paired_device", paired);

        // Seed initial peer roster from owner-signed roster_event_json if included
        const initialDevices = {
          [inv.hostPubkey]: {
            pubkey: inv.hostPubkey,
            name: inv.hostName,
            os: "unknown",
            is_admin: true,
            capabilities: { remote_ask: true, pages: true, protocol: PROTOCOL_V2 },
            active_projects: [],
            last_seen_at: Math.floor(Date.now() / 1000),
          },
        };
        let rosterSeq = 0;
        if (body.roster_event_json) {
          const claims = verifyOwnerRosterEvent(inv.ownerPubkey, body.roster_event_json);
          if (claims) {
            rosterSeq = Number(claims.roster_seq || 0);
            const devs = claims.devices || {};
            for (const [dpk, info] of Object.entries(devs)) {
              const lc = String(dpk).toLowerCase();
              if (lc === pk || !info || typeof info !== "object") continue;
              initialDevices[lc] = {
                pubkey: lc,
                name: String(info.name || lc.slice(0, 12)),
                os: String(info.os || "unknown"),
                is_admin: Boolean(info.is_admin),
                capabilities: parsePeerCapabilities(
                  (info.capabilities && typeof info.capabilities === "object"
                    ? info.capabilities
                    : initialDevices[lc] && initialDevices[lc].capabilities) || {}
                ),
                active_projects: [],
                last_seen_at: Number(info.paired_at || 0),
              };
            }
          }
        }
        await savePeerRoster({ rosterSeq, devices: initialDevices });

        if (settled) return;
        settled = true;
        cleanup();
        resolve(paired);
      } catch (err) {
        if (settled) return;
        settled = true;
        cleanup();
        reject(
          new Error(
            (err && err.message) ||
              "Could not save pairing keys in browser storage (check Private Browsing settings)."
          )
        );
      }
    });

    sock.subscribe("pair-wait", { kinds: [PAIR_EVENT_KIND], "#p": [pk], limit: 10 });
    sock.sendEvent(reqEvt);
    // Ephemeral kind:21059 events are not stored by relays; re-broadcast every 2.5s until
    // approved so a host that finishes connecting slightly later still catches it (host deduplicates by id).
    resendTimer = setInterval(() => {
      try {
        if (sock.ws && sock.ws.readyState === WebSocket.OPEN) {
          sock.sendEvent(reqEvt);
        }
      } catch {}
    }, 2500);
  });
}

// --- Paired Device Helpers & Protocol Envelopes ---

export async function loadPairedDevice() {
  return await idbGet("paired_device");
}

const PAGE_DELETE_TTL_S = 7 * 86400;

export function wrapEnvelope(paired, receiverPubkey, msgType, payload, ttlS = 3600) {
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
  const event = nip59.wrapEvent(rumor, sk, receiverPubkey);
  return { envId, event };
}

export function wrapAndSendEnvelope(sock, paired, receiverPubkey, msgType, payload, ttlS = 3600) {
  const { envId, event } = wrapEnvelope(paired, receiverPubkey, msgType, payload, ttlS);
  sock.sendEvent(event);
  return envId;
}

function collectPeerPubkeys(paired) {
  if (!paired || typeof paired !== "object") return [];
  const selfPk = String(paired.devicePubkey || "").trim().toLowerCase();
  const revoked = new Set();
  if (paired.revokedPubkeys) {
    for (const r of paired.revokedPubkeys) {
      const lc = String(r || "").trim().toLowerCase();
      if (lc) revoked.add(lc);
    }
  }
  const seen = new Set();
  const out = [];
  const add = (raw) => {
    const pk = String(raw || "").trim().toLowerCase();
    if (!pk || pk === selfPk || revoked.has(pk) || seen.has(pk)) return;
    seen.add(pk);
    out.push(pk);
  };

  const peers = paired.peers;
  if (Array.isArray(peers)) {
    for (const entry of peers) {
      if (typeof entry === "string") {
        add(entry);
      } else if (entry && typeof entry === "object") {
        add(entry.pubkey || entry.device_pubkey || entry.pk);
      }
    }
  } else if (peers && typeof peers === "object") {
    for (const [k, v] of Object.entries(peers)) {
      if (v && typeof v === "object") {
        add(v.pubkey || v.device_pubkey || v.pk || k);
      } else {
        add(k);
      }
    }
  } else {
    if (paired.devices && typeof paired.devices === "object") {
      for (const [k, v] of Object.entries(paired.devices)) {
        add((v && typeof v === "object" && (v.pubkey || v.device_pubkey)) || k);
      }
    }
    if (paired.hostPubkey) {
      add(paired.hostPubkey);
    }
  }
  return out;
}

export async function sendPageDelete(sock, paired, cardId, sha256 = "") {
  const peerPubkeys = collectPeerPubkeys(paired);
  const totalPeers = peerPubkeys.length;
  const cleanCardId = String(cardId || "").trim();
  const cleanSha = String(sha256 || "").trim();
  if (!totalPeers || (!cleanCardId && !cleanSha)) {
    return { sentCount: 0, totalPeers };
  }
  if (!sock || typeof sock.sendEvent !== "function" || !paired || !paired.skHex) {
    return { sentCount: 0, totalPeers };
  }
  if (
    typeof sock.ensureConnected === "function" &&
    !sock._closedExplicitly &&
    typeof WebSocket !== "undefined" &&
    (!sock.ws || sock.ws.readyState !== WebSocket.OPEN)
  ) {
    try {
      await sock.ensureConnected(2500);
    } catch {
      return { sentCount: 0, totalPeers };
    }
  }
  const payload = {
    card_id: cleanCardId,
    sha256: cleanSha,
  };
  let sentCount = 0;
  for (const peerPk of peerPubkeys) {
    try {
      const { event } = wrapEnvelope(paired, peerPk, "page/delete", payload, PAGE_DELETE_TTL_S);
      sock.sendEvent(event);
      sentCount += 1;
    } catch {}
  }
  return { sentCount, totalPeers };
}

export function sendPeerPing(sock, paired, receiverPubkey, pingId) {
  return wrapAndSendEnvelope(
    sock,
    paired,
    receiverPubkey,
    "peer/ping",
    {
      ping_id: pingId,
      name: paired.deviceName || "Browser",
      os: "browser",
      sent_ms: Date.now(),
    },
    60
  );
}

export function applyMonotonicStreamUpdate(currentState, payload, maxChars = 16000) {
  const curText = String((currentState && currentState.partialText) || "");
  const curSeq = Number((currentState && currentState.lastSeq) || 0);
  const cap = Math.max(1, Number(maxChars) || 16000);

  const attachSteerMeta = (res) => {
    if (payload && typeof payload.steered === "boolean") {
      res.steered = payload.steered;
    }
    if (payload && payload.steer_missed === true) {
      res.steerMissed = true;
    }
    if (payload && typeof payload.steer_id === "string" && payload.steer_id.trim()) {
      res.steerId = payload.steer_id.trim();
    }
    return res;
  };

  const rawSeq = payload && payload.seq;
  const hasSeq = typeof rawSeq === "number" && Number.isFinite(rawSeq) && rawSeq >= 0;
  if (hasSeq && rawSeq <= curSeq) {
    return attachSteerMeta({ accepted: false, partialText: curText, lastSeq: curSeq });
  }

  const nextSeq = hasSeq ? rawSeq : curSeq;
  const incomingPartial =
    payload && typeof payload.partial_text === "string"
      ? payload.partial_text
      : payload && payload.status && typeof payload.status.partial_text === "string"
        ? payload.status.partial_text
        : null;
  const rawDelta = payload && typeof payload.delta === "string" ? payload.delta : "";
  const rawOffset = payload && payload.offset;
  const hasOffset = typeof rawOffset === "number" && Number.isFinite(rawOffset) && rawOffset >= 0;

  let nextText = curText;
  if (rawDelta && hasOffset) {
    if (rawOffset === curText.length) {
      nextText = `${curText}${rawDelta}`.slice(0, cap);
    } else if (
      rawOffset < curText.length &&
      rawOffset + rawDelta.length > curText.length &&
      curText.slice(rawOffset) === rawDelta.slice(0, curText.length - rawOffset)
    ) {
      nextText = `${curText}${rawDelta.slice(curText.length - rawOffset)}`.slice(0, cap);
    } else if (incomingPartial !== null && incomingPartial.length >= curText.length) {
      nextText = incomingPartial.slice(0, cap);
    }
  } else if (incomingPartial !== null) {
    if (incomingPartial.length >= curText.length) {
      nextText = incomingPartial.slice(0, cap);
    }
  } else if (rawDelta && !hasOffset) {
    nextText = `${curText}${rawDelta}`.slice(0, cap);
  }

  return attachSteerMeta({
    accepted: true,
    partialText: nextText,
    lastSeq: nextSeq,
  });
}

export function parseThreadSyncRes(syncPayload, fallbackMachine = "") {
  if (!syncPayload || typeof syncPayload !== "object") {
    return {
      ok: false,
      machine: String(fallbackMachine || ""),
      thread_id: "",
      latest_thread_id: "",
      threads: null,
      messages: [],
      workers: null,
      proposals: null,
    };
  }
  const ok = syncPayload.ok !== false;
  const resolvedMachine = String(syncPayload.machine || fallbackMachine || "");
  const requestedThreadId = String(syncPayload.thread_id || "").trim();
  const latestThreadId = String(syncPayload.latest_thread_id || "").trim();
  const incomingThreadId = latestThreadId || requestedThreadId;

  const hasRemoteThreads = Array.isArray(syncPayload.threads);
  const threads = hasRemoteThreads
    ? syncPayload.threads
        .filter((t) => t && typeof t === "object" && typeof t.id === "string" && t.id.trim())
        .slice(0, MAX_ASK_THREADS)
        .map((t) => {
          const tid = String(t.id).trim();
          return {
            id: tid,
            title: String(t.title || "").trim().slice(0, 120),
            space_id: String(t.space_id || "").trim().toLowerCase(),
            status: String(t.status || "idle"),
            updated_at: Number(t.updated_at || 0),
            last_preview: String(t.last_preview || "").trim().slice(0, 180),
            machine: String(t.machine || resolvedMachine || ""),
            active: Boolean(t.active || t.status === "working"),
            proposals: Array.isArray(t.proposals) ? sanitizeRuntimeProposals(t.proposals, tid) : [],
          };
        })
    : null;

  const messages = ok && Array.isArray(syncPayload.messages) ? syncPayload.messages : [];
  const workers =
    ok && Array.isArray(syncPayload.workers)
      ? syncPayload.workers
          .filter(
            (w) =>
              w && typeof w === "object" && typeof w.worker_id === "string" && w.worker_id.trim()
          )
          .slice(-20)
          .map((w) => ({
            worker_id: String(w.worker_id).trim(),
            thread_id: String(w.thread_id || incomingThreadId || "").trim(),
            kind: String(w.kind || "local"),
            label: String(w.label || "").trim().slice(0, 120),
            target_peer: String(w.target_peer || "").trim().slice(0, 80),
            status: String(w.status || "running"),
            status_message: String(w.status_message || "").trim().slice(0, 200),
            summary: String(w.summary || "").trim().slice(0, 300),
            error: String(w.error || "").trim().slice(0, 200),
            created_at: Number(w.created_at || 0),
            updated_at: Number(w.updated_at || 0),
          }))
      : null;

  let proposals =
    ok && Array.isArray(syncPayload.proposals)
      ? sanitizeRuntimeProposals(syncPayload.proposals, incomingThreadId)
      : null;
  if (threads && incomingThreadId) {
    const matched = threads.find((t) => t.id === incomingThreadId);
    if (matched && Array.isArray(matched.proposals) && matched.proposals.length) {
      proposals = mergeRuntimeProposals(proposals || [], matched.proposals);
    }
  }

  return {
    ok,
    machine: resolvedMachine,
    thread_id: requestedThreadId,
    latest_thread_id: latestThreadId,
    threads,
    messages,
    workers,
    proposals,
  };
}

export function mergeRemoteThreadSync(
  askThreadsState,
  peerPubkey,
  machineName,
  syncPayload,
  { singlePeerMode = false, idFactory = generateThreadId } = {}
) {
  const peerLc = String(peerPubkey || "").trim().toLowerCase();
  if (!peerLc || !askThreadsState || !syncPayload || typeof syncPayload !== "object") {
    return { changed: false, updatedThreadKeys: [], adoptedThreadId: null };
  }
  if (!askThreadsState.threads || typeof askThreadsState.threads !== "object") {
    askThreadsState.threads = {};
  }

  const nowSec = Math.floor(Date.now() / 1000);
  const peerKey = threadKeyForPeer(peerLc);
  if (!askThreadsState.threads[peerKey]) {
    askThreadsState.threads[peerKey] = createEmptyThread(peerLc, idFactory);
  }

  const parsed = parseThreadSyncRes(syncPayload, machineName || "Machine");
  const hasRemoteThreads = parsed.threads !== null;
  const sanitizedRemoteThreads = parsed.threads;
  const requestedThreadId = parsed.thread_id;
  const incomingThreadId = parsed.latest_thread_id || requestedThreadId;
  const incomingMsgs = parsed.messages;
  const resolvedMachine = parsed.machine || machineName || "Machine";
  const sanitizedRemoteWorkers = parsed.workers;
  const sanitizedProposals = parsed.proposals;

  const targetKeys = [peerKey];
  const autoThread = askThreadsState.threads.auto;
  if (autoThread && typeof autoThread === "object") {
    const autoMatchesPeer =
      autoThread.stickyPeerPubkey === peerLc ||
      (incomingThreadId && autoThread.threadId === incomingThreadId) ||
      (requestedThreadId && autoThread.threadId === requestedThreadId) ||
      (singlePeerMode && !autoThread.stickyPeerPubkey);
    if (autoMatchesPeer) {
      targetKeys.push("auto");
    }
  }

  let changed = false;
  let adoptedThreadId = null;
  const updatedThreadKeys = [];

  for (const tKey of targetKeys) {
    const bucket = askThreadsState.threads[tKey];
    if (!bucket || typeof bucket !== "object") continue;
    const markBucketUpdated = () => {
      bucket.syncedAt = nowSec;
      changed = true;
      if (!updatedThreadKeys.includes(tKey)) {
        updatedThreadKeys.push(tKey);
      }
    };
    if (hasRemoteThreads && sanitizedRemoteThreads !== null) {
      bucket.remoteThreads = sanitizedRemoteThreads;
      const matchedRemote = sanitizedRemoteThreads.find((rt) => rt.id === bucket.threadId);
      if (matchedRemote && matchedRemote.proposals && matchedRemote.proposals.length) {
        bucket.proposals = mergeRuntimeProposals(bucket.proposals || [], matchedRemote.proposals);
      }
      markBucketUpdated();
    }

    if (!incomingThreadId) {
      continue;
    }

    const currentMsgs = Array.isArray(bucket.messages) ? bucket.messages : [];
    const currentThreadHasTurns = currentMsgs.some(
      (m) => m && m.role !== "divider" && m.threadId === bucket.threadId
    );
    if (bucket.threadId !== incomingThreadId) {
      if (
        syncPayload.latest_thread_id &&
        !currentThreadHasTurns &&
        currentMsgs.length === 0 &&
        !bucket.selectedRemoteThreadId
      ) {
        bucket.threadId = incomingThreadId;
        if (tKey === "auto") {
          bucket.stickyPeerPubkey = peerLc;
        }
        adoptedThreadId = incomingThreadId;
        markBucketUpdated();
      } else {
        continue;
      }
    }

    if (sanitizedRemoteWorkers !== null) {
      bucket.remoteWorkers = sanitizedRemoteWorkers;
      markBucketUpdated();
    }

    if (sanitizedProposals !== null) {
      bucket.proposals = mergeRuntimeProposals(bucket.proposals || [], sanitizedProposals);
      markBucketUpdated();
    }

    if (!incomingMsgs.length) {
      continue;
    }

    const otherMsgs = currentMsgs.filter((m) => m && m.threadId !== incomingThreadId);
    const sameMsgs = currentMsgs.filter((m) => m && m.threadId === incomingThreadId);

    const byId = new Map();
    const byRemoteId = new Map();
    const byJobRole = new Map();
    for (const m of sameMsgs) {
      if (m.id) byId.set(m.id, m);
      if (m.remoteMsgId) byRemoteId.set(m.remoteMsgId, m);
      const jid = m.role === "syke" ? m.id : m.reqId;
      if (jid && !m.steered) byJobRole.set(`${jid}:${m.role}`, m);
    }

    for (const rm of incomingMsgs) {
      if (!rm || typeof rm !== "object") continue;
      const rmId = String(rm.id || "").trim();
      const rmRole = String(rm.role || "").toLowerCase() === "user" ? "user" : "syke";
      const rmJobId = String(rm.job_id || "").trim();
      const rmSeq = Number(rm.seq || 0);
      const rmTs = Math.floor(Number(rm.updated_at || rm.created_at || nowSec));
      const rmText = String(rm.text || "");
      const rmStatusRaw = String(rm.status || "completed").toLowerCase();
      const rmStatus =
        rmStatusRaw === "working"
          ? "working"
          : rmStatusRaw === "canceled" || rmStatusRaw === "cancelled"
            ? "cancelled"
            : rmStatusRaw === "error" || rmStatusRaw === "failed"
              ? "error"
              : "done";
      const isSteer = Boolean(rm.meta && (rm.meta.steered || rm.meta.steer));

      let existing =
        (rmId && byRemoteId.get(rmId)) ||
        (rmRole === "syke" && rmJobId && byId.get(rmJobId)) ||
        (rmId && byId.get(rmId)) ||
        (!isSteer && rmJobId ? byJobRole.get(`${rmJobId}:${rmRole}`) : null);

      if (!existing && rmRole === "user" && isSteer) {
        existing =
          sameMsgs.find(
            (m) =>
              m &&
              m.role === "user" &&
              m.steered &&
              String(m.text || "").trim() === rmText.trim() &&
              (!rmJobId || m.reqId === rmJobId)
          ) || null;
      }

      if (existing) {
        if (rmId) {
          existing.remoteMsgId = rmId;
          byRemoteId.set(rmId, existing);
        }
        if (rmSeq > 0) existing.remoteSeq = rmSeq;
        if (rmRole === "user" && isSteer) {
          existing.steered = true;
          existing.steerAcked = true;
        }
        if (rmRole === "syke") {
          if (existing.status === "working" || existing.status === "queued") {
            if (rmStatus === "done" || rmStatus === "cancelled" || rmStatus === "error") {
              existing.status = rmStatus;
              existing.text = rmText || existing.text || (rmStatus === "cancelled" ? "Stopped." : "");
              existing.partialText = "";
              existing.statusText = String(rm.status_message || (rmStatus === "cancelled" ? "Stopped" : ""));
              if (rmTs > 0) existing.ts = rmTs;
            } else if (rm.status_message) {
              existing.statusText = String(rm.status_message);
            }
          } else if (rmStatus === "done" && rmText && !existing.text) {
            existing.text = rmText;
          }
        }
      } else {
        const nextMsg =
          rmRole === "user"
            ? {
                id: rmJobId && !isSteer ? `${rmJobId}-u` : `rem-${rmId || `${rmSeq}-${rmTs}`}`,
                remoteMsgId: rmId || undefined,
                remoteSeq: rmSeq || undefined,
                role: "user",
                threadId: incomingThreadId,
                reqId: rmJobId || undefined,
                text: rmText,
                steered: isSteer || undefined,
                originDevice: String(rm.origin_device || ""),
                ts: rmTs || nowSec,
              }
            : {
                id: rmJobId || `rem-${rmId || `${rmSeq}-${rmTs}`}`,
                remoteMsgId: rmId || undefined,
                remoteSeq: rmSeq || undefined,
                role: "syke",
                threadId: incomingThreadId,
                machine: String(rm.target_machine || resolvedMachine),
                targetPubkey: peerLc,
                status: rmStatus,
                statusText: String(rm.status_message || (rmStatus === "working" ? "Working…" : "")),
                partialText: "",
                text: rmStatus === "working" ? "" : rmText,
                ts: rmTs || nowSec,
                startedAtMs: rmStatus === "working" ? (rmTs || nowSec) * 1000 : undefined,
                lastHeartbeatMs: rmStatus === "working" ? Date.now() : undefined,
              };
        sameMsgs.push(nextMsg);
        if (nextMsg.id) byId.set(nextMsg.id, nextMsg);
        if (rmId) byRemoteId.set(rmId, nextMsg);
        if (rmJobId && !isSteer) byJobRole.set(`${rmJobId}:${rmRole}`, nextMsg);
      }
      if (rmTs > Number(bucket.updatedAt || 0)) {
        bucket.updatedAt = rmTs;
      }
    }

    // Keep synced thread messages ordered chronologically by remoteSeq when present
    sameMsgs.sort((a, b) => {
      const sa = Number(a.remoteSeq || 0);
      const sb = Number(b.remoteSeq || 0);
      if (sa > 0 && sb > 0 && sa !== sb) return sa - sb;
      if (sa > 0 && sb === 0) return -1;
      if (sa === 0 && sb > 0) return 1;
      return Number(a.ts || 0) - Number(b.ts || 0);
    });
    // Keep any local un-synced mid-flight steer message positioned immediately before its target reply
    const unsyncedSteers = sameMsgs.filter(
      (m) => m && !Number(m.remoteSeq || 0) && m.role === "user" && m.steered && m.reqId
    );
    for (const sm of unsyncedSteers) {
      const curIdx = sameMsgs.indexOf(sm);
      const targetIdx = sameMsgs.findIndex((m) => m && m.role === "syke" && m.id === sm.reqId);
      if (curIdx >= 0 && targetIdx >= 0 && curIdx > targetIdx) {
        sameMsgs.splice(curIdx, 1);
        const nextTargetIdx = sameMsgs.findIndex(
          (m) => m && m.role === "syke" && m.id === sm.reqId
        );
        if (nextTargetIdx >= 0) {
          sameMsgs.splice(nextTargetIdx, 0, sm);
        } else {
          sameMsgs.push(sm);
        }
      }
    }

    bucket.messages = [...otherMsgs, ...sameMsgs].slice(-MAX_ASK_THREAD);
    markBucketUpdated();
  }

  return { changed, updatedThreadKeys, adoptedThreadId };
}

export function sendTaskCancel(sock, paired, receiverPubkey, reqId, reason = "user_cancelled") {
  const cleanId = String(reqId || "").trim();
  if (!cleanId) throw new Error("Missing req_id for task/cancel");
  return wrapAndSendEnvelope(
    sock,
    paired,
    receiverPubkey,
    "task/cancel",
    {
      jsonrpc: "2.0",
      method: "tasks/cancel",
      id: cleanId,
      req_id: cleanId,
      request_id: cleanId,
      reason: String(reason || "user_cancelled"),
      params: { id: cleanId },
    },
    120
  );
}

export function sendTaskSteer(
  sock,
  paired,
  receiverPubkey,
  { contextId, reqId = "", steerId = "", message, mode = "steer" } = {}
) {
  const cleanCtx = String(contextId || "").trim();
  const cleanReq = String(reqId || "").trim();
  const cleanSteerId = String(steerId || "").trim();
  const cleanMsg = String(message || "").trim();
  const cleanMode = String(mode || "").trim().toLowerCase() === "follow_up" ? "follow_up" : "steer";
  if (!cleanCtx && !cleanReq) throw new Error("Missing contextId for task/steer");
  if (!cleanMsg) throw new Error("Missing message for task/steer");
  const primaryId = cleanReq || cleanCtx;
  const payload = {
    jsonrpc: "2.0",
    method: "tasks/steer",
    id: primaryId,
    req_id: cleanReq,
    request_id: cleanReq,
    context_id: cleanCtx,
    thread_id: cleanCtx,
    message: cleanMsg,
    mode: cleanMode,
    params: {
      id: primaryId,
      contextId: cleanCtx,
      message: cleanMsg,
      mode: cleanMode,
    },
  };
  if (cleanSteerId) {
    payload.steer_id = cleanSteerId;
    payload.params.steer_id = cleanSteerId;
  }
  return wrapAndSendEnvelope(sock, paired, receiverPubkey, "task/steer", payload, 120);
}

export function mergeControlResult(
  askThreadsState,
  peerPubkey,
  controlPayload,
  { singlePeerMode = false, idFactory = generateThreadId } = {}
) {
  const peerLc = String(peerPubkey || "").trim().toLowerCase();
  if (!askThreadsState || !controlPayload || typeof controlPayload !== "object") {
    return { changed: false, updatedThreadKeys: [], proposal: null, proposalId: "", error: "" };
  }
  const topProposalId = String(controlPayload.proposal_id || controlPayload.id || "").trim();
  const topError =
    controlPayload.ok === false && typeof controlPayload.error === "string"
      ? controlPayload.error.trim().slice(0, 300)
      : "";
  const hasNestedProposal =
    controlPayload.proposal && typeof controlPayload.proposal === "object";
  if (!hasNestedProposal && (controlPayload.proposal === null || typeof controlPayload.status === "number")) {
    return {
      changed: false,
      updatedThreadKeys: [],
      proposal: null,
      proposalId: topProposalId,
      error: topError,
    };
  }
  const rawProp = hasNestedProposal ? controlPayload.proposal : controlPayload;
  const proposal = sanitizeRuntimeProposal(rawProp, String(controlPayload.thread_id || ""));
  if (!proposal) {
    return {
      changed: false,
      updatedThreadKeys: [],
      proposal: null,
      proposalId: topProposalId,
      error: topError,
    };
  }
  if (!askThreadsState.threads || typeof askThreadsState.threads !== "object") {
    askThreadsState.threads = {};
  }

  const targetKeys = new Set();
  if (peerLc) {
    const peerKey = threadKeyForPeer(peerLc);
    if (!askThreadsState.threads[peerKey]) {
      askThreadsState.threads[peerKey] = createEmptyThread(peerLc, idFactory);
    }
    targetKeys.add(peerKey);
  }

  for (const [tKey, bucket] of Object.entries(askThreadsState.threads)) {
    if (!bucket || typeof bucket !== "object") continue;
    const hasProposal =
      Array.isArray(bucket.proposals) && bucket.proposals.some((p) => p && p.id === proposal.id);
    const matchesThreadId = Boolean(proposal.thread_id && bucket.threadId === proposal.thread_id);
    const matchesAutoPeer =
      tKey === "auto" &&
      peerLc &&
      (bucket.stickyPeerPubkey === peerLc || (singlePeerMode && !bucket.stickyPeerPubkey));
    if (hasProposal || matchesThreadId || matchesAutoPeer) {
      targetKeys.add(tKey);
    }
  }

  const nowSec = Math.floor(Date.now() / 1000);
  const updatedThreadKeys = [];
  let changed = false;

  for (const tKey of targetKeys) {
    const bucket = askThreadsState.threads[tKey];
    if (!bucket || typeof bucket !== "object") continue;
    bucket.proposals = mergeRuntimeProposals(bucket.proposals || [], [proposal]);
    if (Array.isArray(bucket.remoteThreads) && proposal.thread_id) {
      for (const rt of bucket.remoteThreads) {
        if (rt && rt.id === proposal.thread_id) {
          rt.proposals = mergeRuntimeProposals(rt.proposals || [], [proposal]);
        }
      }
    }
    bucket.updatedAt = Math.max(Number(bucket.updatedAt || 0), Math.floor(proposal.updated_at || nowSec));
    changed = true;
    updatedThreadKeys.push(tKey);
  }

  return {
    changed,
    updatedThreadKeys,
    proposal,
    proposalId: proposal.id,
    error: topError,
  };
}

export function sendControlAction(
  sock,
  paired,
  receiverPubkey,
  { proposalId, decision, apiKey = "", oauthCode = "" } = {}
) {
  const cleanId = String(proposalId || "").trim();
  const cleanDecision = String(decision || "").trim().toLowerCase();
  if (!cleanId) throw new Error("Missing proposalId for control/action");
  if (!["approve", "reject", "oauth_input"].includes(cleanDecision)) {
    throw new Error(`Invalid decision for control/action: ${cleanDecision}`);
  }
  const payload = {
    proposal_id: cleanId,
    decision: cleanDecision,
  };
  const cleanApiKey = typeof apiKey === "string" ? apiKey.trim() : "";
  const cleanOauthCode = typeof oauthCode === "string" ? oauthCode.trim() : "";
  if (cleanApiKey) {
    payload.api_key = cleanApiKey;
  }
  if (cleanOauthCode) {
    payload.oauth_code = cleanOauthCode;
  }
  return wrapAndSendEnvelope(sock, paired, receiverPubkey, "control/action", payload, 120);
}

export function sendThreadSyncReq(
  sock,
  paired,
  receiverPubkey,
  { threadId = "", afterSeq = 0, limit = 40, includeLatest = true, syncId = "" } = {}
) {
  const cleanSyncId =
    String(syncId || "").trim() ||
    (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
      ? `sync-${crypto.randomUUID().slice(0, 12)}`
      : `sync-${Date.now().toString(36)}`);
  return wrapAndSendEnvelope(
    sock,
    paired,
    receiverPubkey,
    "thread/sync_req",
    {
      sync_id: cleanSyncId,
      thread_id: String(threadId || "").trim(),
      after_seq: Math.max(0, Number(afterSeq) || 0),
      limit: Math.max(1, Math.min(Number(limit) || 40, 100)),
      include_latest: Boolean(includeLatest),
    },
    120
  );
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
    if (!verifyEvent(certEvt) || certEvt.kind !== 30078) return false;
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

// --- Native E2EE Web Push Helpers (Zero-Plaintext VAPID via syke-relay) ---

async function sha256HexString(text) {
  const data = new TextEncoder().encode(String(text || ""));
  const digest = await crypto.subtle.digest("SHA-256", data);
  return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, "0")).join("");
}

export function base64UrlToUint8Array(b64url) {
  const norm = String(b64url || "")
    .trim()
    .replace(/-/g, "+")
    .replace(/_/g, "/");
  const pad = norm.length % 4 === 0 ? "" : "=".repeat(4 - (norm.length % 4));
  const raw = atob(norm + pad);
  const out = new Uint8Array(raw.length);
  for (let i = 0; i < raw.length; i += 1) {
    out[i] = raw.charCodeAt(i);
  }
  return out;
}

export async function buildRelayHttpAuthHeader(skHex, action, bodyText = "") {
  const skBytes = hexToBytes(skHex);
  const now = Math.floor(Date.now() / 1000);
  const tags = [
    ["t", String(action || "").trim()],
    ["expiration", String(now + 120)],
  ];
  if (bodyText) {
    tags.push(["x", await sha256HexString(bodyText)]);
  }
  const evt = finalizeEvent(
    {
      kind: 24242,
      created_at: now,
      tags,
      content: `authorize ${action}`,
    },
    skBytes
  );
  return `Nostr ${btoa(JSON.stringify(evt))}`;
}

export async function fetchRelayVapidPublicKey(relayHttpUrl) {
  const base = String(relayHttpUrl || "").replace(/\/+$/, "");
  if (!base) throw new Error("Missing relay HTTP URL");
  const resp = await fetch(`${base}/push/vapid-public-key`, {
    method: "GET",
    mode: "cors",
    credentials: "omit",
  });
  if (!resp.ok) {
    throw new Error(`Relay push unavailable (HTTP ${resp.status})`);
  }
  const data = await resp.json();
  if (!data || !data.public_key) {
    throw new Error("Relay did not return a VAPID public key");
  }
  return String(data.public_key).trim();
}

export async function registerRelayPushSubscription(relayHttpUrl, skHex, subscription) {
  const base = String(relayHttpUrl || "").replace(/\/+$/, "");
  if (!base) throw new Error("Missing relay HTTP URL");
  const jsonSub =
    subscription && typeof subscription.toJSON === "function"
      ? subscription.toJSON()
      : subscription;
  const body = JSON.stringify({
    endpoint: String((jsonSub && jsonSub.endpoint) || ""),
    keys: {
      p256dh: String((jsonSub && jsonSub.keys && jsonSub.keys.p256dh) || ""),
      auth: String((jsonSub && jsonSub.keys && jsonSub.keys.auth) || ""),
    },
  });
  const auth = await buildRelayHttpAuthHeader(skHex, "push_subscribe", body);
  const resp = await fetch(`${base}/push/subscribe`, {
    method: "PUT",
    mode: "cors",
    credentials: "omit",
    headers: {
      Authorization: auth,
      "Content-Type": "application/json",
    },
    body,
  });
  if (!resp.ok) {
    const detail = await resp.text().catch(() => "");
    throw new Error(detail.trim() || `Push subscribe failed (HTTP ${resp.status})`);
  }
  return await resp.json();
}

export async function unregisterRelayPushSubscription(relayHttpUrl, skHex, endpoint = "") {
  const base = String(relayHttpUrl || "").replace(/\/+$/, "");
  if (!base) return { ok: false };
  const auth = await buildRelayHttpAuthHeader(skHex, "push_unsubscribe");
  const qs = endpoint ? `?endpoint=${encodeURIComponent(endpoint)}` : "";
  const resp = await fetch(`${base}/push/subscribe${qs}`, {
    method: "DELETE",
    mode: "cors",
    credentials: "omit",
    headers: { Authorization: auth },
  });
  if (!resp.ok) return { ok: false };
  return await resp.json().catch(() => ({ ok: true }));
}
