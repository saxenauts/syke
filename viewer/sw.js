// Syke PWA Service Worker — Zero-plaintext Web Push wake-ups with on-device E2EE decryption.
// The relay and push service (APNs/FCM) never see plaintext: they deliver an empty wake-up
// tickle only for explicit ["push", "1"] envelopes, and this worker connects directly to
// your relay over NIP-42 WSS, unwraps the NIP-59 gift wrap locally using your IndexedDB
// device key, and displays the real machine + decrypted snippet.

import { finalizeEvent, hexToBytes, nip59 } from "./vendor/nostr-tools.bundle.mjs";

const DB_NAME = "syke_device_v1";
const STORE_NAME = "kv";
const NOTIFIED_IDS_KEY = "sw_notified_env_ids";
const MAX_NOTIFIED_IDS = 64;
const FETCH_DEADLINE_MS = 8000;
const PUSH_FETCH_LIMIT = 200;
const PUSH_LOOKBACK_SECONDS = 3 * 86400;

export function buildPushReqFilter(devicePubkey, nowSec = Math.floor(Date.now() / 1000)) {
  const safeNow = Math.floor(Number(nowSec || 0));
  return {
    kinds: [1059],
    "#p": [String(devicePubkey || "").trim().toLowerCase()],
    since: Math.max(0, safeNow - PUSH_LOOKBACK_SECONDS),
    limit: PUSH_FETCH_LIMIT,
  };
}

export function buildNotificationUrl({ threadId = "", senderPubkey = "", cardId = "" } = {}) {
  const cleanCard = String(cardId || "").trim();
  if (cleanCard) {
    return `./#page=${encodeURIComponent(cleanCard)}`;
  }
  const params = new URLSearchParams();
  const cleanThread = String(threadId || "").trim();
  const cleanPeer = String(senderPubkey || "").trim().toLowerCase();
  if (cleanThread) params.set("thread", cleanThread);
  if (cleanPeer) params.set("peer", cleanPeer);
  const qs = params.toString();
  return qs ? `./#/ask?${qs}` : "./#/ask";
}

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

async function idbGet(key) {
  const db = await openDb();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(STORE_NAME, "readonly");
    const req = tx.objectStore(STORE_NAME).get(key);
    req.onsuccess = () => resolve(req.result ?? null);
    req.onerror = () => reject(req.error);
  });
}

async function idbSet(key, val) {
  const db = await openDb();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(STORE_NAME, "readwrite");
    tx.objectStore(STORE_NAME).put(val, key);
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error);
  });
}

function hasPushTag(evt) {
  if (!evt || !Array.isArray(evt.tags)) return false;
  for (const tag of evt.tags) {
    if (Array.isArray(tag) && tag.length >= 2 && tag[0] === "push") {
      const v = String(tag[1] || "").trim().toLowerCase();
      if (v && v !== "0" && v !== "false") return true;
    }
  }
  return false;
}

function cleanSnippet(raw, maxLen = 150) {
  const plain = String(raw || "")
    .replace(/```[\s\S]*?```/g, " ")
    .replace(/`([^`]+)`/g, "$1")
    .replace(/\[([^\]]+)\]\([^)]+\)/g, "$1")
    .replace(/[#*_>~]+/g, " ")
    .replace(/\s+/g, " ")
    .trim();
  if (!plain) return "";
  return plain.length > maxLen ? `${plain.slice(0, maxLen - 1).trimEnd()}…` : plain;
}

export function formatDecryptedNotification(env, senderPubkey, rosterDevices = {}) {
  if (!env || typeof env !== "object") return null;
  const type = String(env.type || "");
  const payload = env.payload && typeof env.payload === "object" ? env.payload : {};
  const pk = String(senderPubkey || "").trim().toLowerCase();
  const rosterName = rosterDevices && pk && rosterDevices[pk] && rosterDevices[pk].name;
  const machine =
    String(
      payload.machine ||
        (payload.thread && payload.thread.origin_machine) ||
        rosterName ||
        "Syke"
    ).trim() || "Syke";

  if (payload._blob_ref) {
    return {
      envId: String(env.id || ""),
      title: `Syke · ${machine}`,
      body: "Long reply ready — tap to read.",
      tag: "syke-update",
      url: buildNotificationUrl({ senderPubkey: pk }),
      threadId: "",
      senderPubkey: pk,
    };
  }

  if (type === "task/result") {
    const threadId = String(payload.context_id || "").trim();
    const text = cleanSnippet(payload.answer || payload.error || "");
    return {
      envId: String(env.id || ""),
      title: `Syke · ${machine}`,
      body: text || "Reply ready in your chat.",
      tag: threadId || "syke-update",
      url: buildNotificationUrl({ threadId, senderPubkey: pk }),
      threadId,
      senderPubkey: pk,
    };
  }

  if (type === "thread/sync_res") {
    const thread = payload.thread && typeof payload.thread === "object" ? payload.thread : {};
    const threadId = String(thread.id || "").trim();
    const proposals = Array.isArray(payload.proposals) ? payload.proposals : [];
    const pendingCard = [...proposals]
      .reverse()
      .find((p) => p && String(p.status || "").toLowerCase() === "pending");
    if (pendingCard && pendingCard.title) {
      return {
        envId: String(env.id || ""),
        title: `Approve on ${machine}`,
        body: cleanSnippet(pendingCard.title, 150),
        tag: pendingCard.id || threadId || "syke-approval",
        url: buildNotificationUrl({ threadId, senderPubkey: pk }),
        threadId,
        senderPubkey: pk,
      };
    }

    const msgs = Array.isArray(payload.messages) ? payload.messages : [];
    const lastAssistant = [...msgs]
      .reverse()
      .find((m) => m && m.role === "assistant" && String(m.text || "").trim());
    const text = lastAssistant ? cleanSnippet(lastAssistant.text, 150) : "";
    const threadTitle = String(thread.title || "").trim();
    const title =
      threadTitle && threadTitle !== "New chat" && threadTitle.length <= 40
        ? `${machine} · ${threadTitle}`
        : `Syke · ${machine}`;
    return {
      envId: String(env.id || ""),
      title,
      body: text || "New update waiting in your chat.",
      tag: threadId || "syke-update",
      url: buildNotificationUrl({ threadId, senderPubkey: pk }),
      threadId,
      senderPubkey: pk,
    };
  }

  if (type === "page/card") {
    const cardId = String(payload.card_id || "").trim();
    return {
      envId: String(env.id || ""),
      title: `Syke · ${machine}`,
      body: cleanSnippet(payload.title || "New encrypted page ready.", 150),
      tag: cardId ? `syke-page-${cardId}` : "syke-page",
      url: cardId ? buildNotificationUrl({ cardId }) : "./",
      threadId: "",
      senderPubkey: pk,
    };
  }

  return null;
}

function fetchRecentPushEvents(paired) {
  return new Promise((resolve) => {
    if (!paired || !paired.relayWs || !paired.skHex || !paired.devicePubkey) {
      resolve([]);
      return;
    }
    const collected = [];
    let reqAttempt = 0;
    let subId = "";
    let reqSent = false;
    let settled = false;
    let ws = null;
    let authTimer = null;

    const finish = () => {
      if (settled) return;
      settled = true;
      if (authTimer) clearTimeout(authTimer);
      clearTimeout(deadlineTimer);
      try {
        if (ws && ws.readyState === WebSocket.OPEN) {
          if (subId) ws.send(JSON.stringify(["CLOSE", subId]));
          ws.close();
        }
      } catch {}
      resolve(collected);
    };

    const sendReq = () => {
      if (reqSent || settled || !ws || ws.readyState !== WebSocket.OPEN) return;
      reqSent = true;
      reqAttempt += 1;
      subId = `swp_${Date.now().toString(36)}_${reqAttempt}`;
      try {
        ws.send(JSON.stringify(["REQ", subId, buildPushReqFilter(paired.devicePubkey)]));
      } catch {
        finish();
      }
    };

    const deadlineTimer = setTimeout(finish, FETCH_DEADLINE_MS);

    try {
      ws = new WebSocket(paired.relayWs);
    } catch {
      finish();
      return;
    }

    ws.onopen = () => {
      authTimer = setTimeout(sendReq, 400);
    };

    ws.onmessage = (ev) => {
      let msg;
      try {
        msg = JSON.parse(String(ev.data || ""));
      } catch {
        return;
      }
      if (!Array.isArray(msg) || msg.length < 2) return;
      const kind = msg[0];
      if (kind === "AUTH" && typeof msg[1] === "string") {
        try {
          const sk = hexToBytes(paired.skHex);
          const authEvt = finalizeEvent(
            {
              kind: 22242,
              created_at: Math.floor(Date.now() / 1000),
              tags: [
                ["relay", paired.relayWs],
                ["challenge", msg[1]],
              ],
              content: "",
            },
            sk
          );
          // Allow re-sending REQ after NIP-42 AUTH even if an unauthed REQ already fired.
          reqSent = false;
          ws.send(JSON.stringify(["AUTH", authEvt]));
          if (authTimer) clearTimeout(authTimer);
          authTimer = setTimeout(sendReq, 120);
        } catch {
          finish();
        }
      } else if (kind === "OK" && !reqSent) {
        sendReq();
      } else if (kind === "CLOSED" && msg[1] === subId) {
        const reason = String(msg[2] || "").toLowerCase();
        if (reason.includes("auth-required")) {
          reqSent = false;
        } else {
          finish();
        }
      } else if (kind === "EVENT" && msg[1] === subId && msg[2]) {
        if (hasPushTag(msg[2])) {
          collected.push(msg[2]);
        }
      } else if (kind === "EOSE" && msg[1] === subId) {
        finish();
      }
    };

    ws.onerror = finish;
    ws.onclose = finish;
  });
}

export function selectNewestPushNotification(
  events,
  sk,
  devices = {},
  notified = new Set(),
  unwrapFn = nip59.unwrapEvent
) {
  if (!Array.isArray(events) || !events.length) return null;
  const candidates = [];
  for (const evt of events) {
    if (!hasPushTag(evt)) continue;
    try {
      const unwrapped = unwrapFn(evt, sk);
      const env = JSON.parse(unwrapped.content);
      if (!env || typeof env !== "object") continue;
      const envId = String(env.id || "");
      if (envId && notified.has(envId)) continue;
      const item = formatDecryptedNotification(env, unwrapped.pubkey, devices);
      if (item) {
        candidates.push({ sentAt: Number(env.sent_at || 0), item });
      }
    } catch {
      // Ignore undecryptable or malformed events.
    }
  }
  if (!candidates.length) return null;
  candidates.sort((a, b) => b.sentAt - a.sentAt);
  return candidates[0].item;
}

async function resolveDecryptedPushNotification() {
  try {
    const paired = await idbGet("paired_device");
    if (!paired || !paired.skHex || !paired.devicePubkey || !paired.relayWs) {
      return null;
    }
    const [events, roster, notifiedRaw] = await Promise.all([
      fetchRecentPushEvents(paired),
      idbGet("peer_roster").catch(() => null),
      idbGet(NOTIFIED_IDS_KEY).catch(() => []),
    ]);
    if (!events.length) return null;

    const notified = new Set(Array.isArray(notifiedRaw) ? notifiedRaw : []);
    const sk = hexToBytes(paired.skHex);
    const devices = (roster && roster.devices) || {};
    const best = selectNewestPushNotification(events, sk, devices, notified);
    if (!best) return null;
    if (best.envId) {
      notified.add(best.envId);
      await idbSet(NOTIFIED_IDS_KEY, Array.from(notified).slice(-MAX_NOTIFIED_IDS)).catch(() => {});
    }
    return best;
  } catch {
    return null;
  }
}

if (typeof self !== "undefined" && typeof self.addEventListener === "function") {
  self.addEventListener("install", () => {
    self.skipWaiting();
  });

  self.addEventListener("activate", (event) => {
    event.waitUntil(self.clients.claim());
  });

  self.addEventListener("push", (event) => {
    const show = (async () => {
      const clients = await self.clients.matchAll({
        type: "window",
        includeUncontrolled: true,
      });
      for (const client of clients) {
        try {
          client.postMessage({ type: "syke_push_wakeup", ts: Date.now() });
        } catch {}
      }

      const decrypted = await resolveDecryptedPushNotification();
      const title = decrypted ? decrypted.title : "Syke";
      const body = decrypted ? decrypted.body : "A reply or alert is waiting in your chat.";
      const tag = decrypted ? decrypted.tag : "syke-update";
      const data = decrypted
        ? {
            url: decrypted.url,
            threadId: decrypted.threadId,
            senderPubkey: decrypted.senderPubkey,
          }
        : { url: "./#/ask", threadId: "", senderPubkey: "" };

      await self.registration.showNotification(title, {
        body,
        icon: "./apple-touch-icon.png",
        badge: "./apple-touch-icon.png",
        tag,
        renotify: true,
        data,
      });
    })();
    event.waitUntil(show);
  });

  self.addEventListener("notificationclick", (event) => {
    event.notification.close();
    const ndata = (event.notification && event.notification.data) || {};
    const targetUrl = ndata.url || "./#/ask";
    event.waitUntil(
      self.clients
        .matchAll({ type: "window", includeUncontrolled: true })
        .then((clientList) => {
          for (const client of clientList) {
            if ("focus" in client) {
              try {
                client.postMessage({
                  type: "syke_push_open",
                  ts: Date.now(),
                  threadId: ndata.threadId || "",
                  senderPubkey: ndata.senderPubkey || "",
                  url: targetUrl,
                });
              } catch {}
              return client.focus();
            }
          }
          if (self.clients.openWindow) {
            return self.clients.openWindow(targetUrl);
          }
          return undefined;
        })
    );
  });
}
