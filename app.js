// Syke Open-Source Static Viewer + Paired iPad Shelf PWA + Remote E2EE Talk to Syke.
// Zero runtime CDNs. Decrypts locally via WebCrypto and renders inside an isolated null-origin sandbox.

import {
  BrowserRelaySocket,
  idbClearAll,
  loadCachedCards,
  loadPairedDevice,
  saveCachedCards,
  startBrowserPairing,
  unwrapGiftWrapEvent,
  verifyEnvelopeCert,
  wrapAndSendEnvelope,
} from "./shelf_client.js";

const BLOB_VERSION = 0x01;
const BLOB_AAD = new TextEncoder().encode("syke-blob-v1");
const HEX64_RE = /^[0-9a-f]{64}$/i;

const statusPanel = document.getElementById("statusPanel");
const panelHeading = document.getElementById("panelHeading");
const panelBody = document.getElementById("panelBody");
const ipadNote = document.getElementById("ipadNote");
const sasBox = document.getElementById("sasBox");
const sasCode = document.getElementById("sasCode");
const pageTitle = document.getElementById("pageTitle");
const pageMeta = document.getElementById("pageMeta");
const trustBadge = document.getElementById("trustBadge");
const statusDot = document.getElementById("statusDot");
const copyLinkBtn = document.getElementById("copyLinkBtn");
const unpairBtn = document.getElementById("unpairBtn");
const sandboxFrame = document.getElementById("sandboxFrame");
const shelfAside = document.getElementById("shelfAside");
const shelfList = document.getElementById("shelfList");
const refreshShelfBtn = document.getElementById("refreshShelfBtn");
const askDrawer = document.getElementById("askDrawer");
const askLog = document.getElementById("askLog");
const askInput = document.getElementById("askInput");
const askSendBtn = document.getElementById("askSendBtn");
const linkToast = document.getElementById("linkToast");
const toastHref = document.getElementById("toastHref");
const toastClose = document.getElementById("toastClose");
const buildSha = document.getElementById("buildSha");

let activeShareUrl = null;
let pendingHtml = null;
let renderSeq = 0;
let activeSocket = null;
let pairedDevice = null;
let shelfCards = [];
let pendingAskRequestId = null;
let latestAskTs = 0;
const seenEnvelopeIds = new Set();

// --- Helpers ---

function parseHashParams(rawHash) {
  const clean = (rawHash || "").replace(/^#\/?/, "");
  const params = new URLSearchParams(clean);
  return {
    raw: clean,
    b: (params.get("b") || "").trim().toLowerCase(),
    r: (params.get("r") || "").trim(),
    k: (params.get("k") || "").trim(),
    pair: (params.get("pair") || "").trim(),
  };
}

function b64urlToBytes(str) {
  let s = str.replace(/-/g, "+").replace(/_/g, "/");
  while (s.length % 4 !== 0) s += "=";
  const bin = atob(s);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

function b64ToBytes(str) {
  const bin = atob(str);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

function toHex(buf) {
  return Array.from(new Uint8Array(buf))
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
}

function normalizeRelayUrl(rParam) {
  if (!rParam) return "https://relay.mysyke.com";
  if (/^https?:\/\//i.test(rParam)) {
    const u = new URL(rParam);
    if (u.protocol === "http:" && !["127.0.0.1", "localhost"].includes(u.hostname)) {
      throw new Error("Refusing insecure http:// relay for non-localhost host");
    }
    return rParam.replace(/\/+$/, "");
  }
  return `https://${rParam.replace(/\/+$/, "")}`;
}

async function gunzipToString(bytes) {
  if (typeof DecompressionStream === "undefined") {
    throw new Error("Browser does not support DecompressionStream('gzip')");
  }
  const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream("gzip"));
  return await new Response(stream).text();
}

async function decryptSykeBlob(rawBytes, expectedSha256, keyB64url) {
  const digestHex = toHex(await crypto.subtle.digest("SHA-256", rawBytes));
  if (digestHex !== expectedSha256.toLowerCase()) {
    throw new Error(
      `Blob integrity check failed (${digestHex.slice(0, 12)} != ${expectedSha256.slice(0, 12)})`
    );
  }
  const u8 = new Uint8Array(rawBytes);
  if (u8.length < 1 + 12 + 16) throw new Error("Encrypted blob is truncated");
  if (u8[0] !== BLOB_VERSION) throw new Error(`Unsupported blob version: ${u8[0]}`);

  const nonce = u8.slice(1, 13);
  const ciphertext = u8.slice(13);
  const rawKey = b64urlToBytes(keyB64url);
  if (rawKey.length !== 32) throw new Error("Invalid 256-bit unlock key length");

  const cryptoKey = await crypto.subtle.importKey("raw", rawKey, { name: "AES-GCM" }, false, [
    "decrypt",
  ]);
  const plainBuf = await crypto.subtle.decrypt(
    { name: "AES-GCM", iv: nonce, additionalData: BLOB_AAD },
    cryptoKey,
    ciphertext
  );

  const envelope = JSON.parse(new TextDecoder().decode(plainBuf));
  if (!envelope || envelope.v !== 1 || typeof envelope.body !== "string") {
    throw new Error("Invalid Syke blob envelope");
  }
  const bodyBytes = b64ToBytes(envelope.body);
  const html =
    envelope.encoding === "gzip+base64"
      ? await gunzipToString(bodyBytes)
      : new TextDecoder().decode(bodyBytes);
  return { html, meta: envelope };
}

function showError(heading, detail) {
  statusDot.style.background = "#B91C1C";
  trustBadge.textContent = "Error";
  trustBadge.style.color = "#B91C1C";
  panelHeading.textContent = heading;
  panelBody.innerHTML = `<span class="err">${String(detail).replace(/</g, "&lt;")}</span>`;
  statusPanel.style.display = "block";
  sandboxFrame.style.display = "none";
}

function deliverHtmlToSandbox(html) {
  pendingHtml = html;
  renderSeq += 1;
  sandboxFrame.style.display = "block";
  sandboxFrame.src = `./sandbox/frame.html?r=${renderSeq}`;
}

async function openEncryptedBlob(b, relayUrl, k) {
  panelHeading.textContent = "Downloading & unlocking locally…";
  panelBody.textContent = `Fetching encrypted blob ${b.slice(0, 12)}… from ${relayUrl}`;
  statusPanel.style.display = "block";
  sandboxFrame.style.display = "none";

  let resp = await fetch(`${relayUrl}/blob/${b}`, { mode: "cors", credentials: "omit" });
  if (resp.status === 404) {
    resp = await fetch(`${relayUrl}/${b}`, { mode: "cors", credentials: "omit" });
  }
  if (!resp.ok) {
    throw new Error(`Locker returned HTTP ${resp.status} (link may have expired)`);
  }
  const rawBuf = await resp.arrayBuffer();
  const { html, meta } = await decryptSykeBlob(rawBuf, b, k);

  pageTitle.textContent = meta.title || "Untitled Syke Page";
  document.title = `${pageTitle.textContent} — Syke`;
  const kb = Math.max(1, Math.round(rawBuf.byteLength / 1024));
  pageMeta.textContent = `${meta.source_machine || "device"} · ${kb} KB · verified SHA-256`;
  trustBadge.textContent = "Unlocked locally · Sandboxed";
  statusDot.style.background = "#0F766E";
  deliverHtmlToSandbox(html);
}

// --- Paired Shelf UI & Remote Talk to Syke ---

function renderShelfList() {
  shelfList.innerHTML = "";
  if (!shelfCards.length) {
    shelfList.innerHTML =
      '<div style="padding:10px; font-size:12.5px; color:var(--ink-2);">No pinned pages synced yet. Run <code>syke page pin ./index.html</code> on your Mac.</div>';
    return;
  }
  shelfCards.forEach((card, idx) => {
    const btn = document.createElement("button");
    btn.className = "shelf-item";
    const statusLabel = card.cached
      ? `● Cached · ${card.source_machine || "device"} (works asleep)`
      : `○ Live on ${card.source_machine || "device"}`;
    btn.innerHTML = `<strong>${String(card.title || "Untitled").replace(/</g, "&lt;")}</strong><small>${statusLabel}</small>`;
    btn.addEventListener("click", async () => {
      shelfList.querySelectorAll(".shelf-item").forEach((el, i) => el.classList.toggle("active", i === idx));
      try {
        await openEncryptedBlob(
          card.sha256,
          normalizeRelayUrl(card.relay_url || pairedDevice.relayHttp),
          card.key_b64url
        );
      } catch (err) {
        showError("Could not open pinned page", err.message || err);
      }
    });
    shelfList.appendChild(btn);
  });
}

async function activatePairedShelf(device) {
  pairedDevice = device;
  shelfAside.classList.add("visible");
  askDrawer.classList.add("visible");
  unpairBtn.style.display = "inline-block";
  pageTitle.textContent = `Syke Shelf (${device.deviceName})`;
  pageMeta.textContent = `paired with ${device.hostName}`;
  trustBadge.textContent = "Paired E2EE Device";

  shelfCards = await loadCachedCards();
  renderShelfList();

  panelHeading.textContent = `Connected to ${device.hostName}`;
  panelBody.textContent =
    "Tap any pinned page on the left to unlock it locally (works even if your MacBook is asleep), or ask Syke a question below.";

  const skBytes = new Uint8Array(
    device.skHex.match(/.{2}/g).map((h) => parseInt(h, 16))
  );
  activeSocket = new BrowserRelaySocket(device.relayWs, skBytes);
  const shelfFilter = () => ({
    kinds: [1059],
    "#p": [device.devicePubkey],
    since: Math.max(0, Math.floor(Date.now() / 1000) - 30 * 86400),
    limit: 200,
  });

  activeSocket.onMessage(async (msg) => {
    if (msg[0] !== "EVENT" || !msg[2]) return;
    const evt = msg[2];
    if (evt.kind !== 1059) return;
    try {
      const res = unwrapGiftWrapEvent(device, evt);
      if (!res) return;
      const { senderPubkey, envelope } = res;
      if (!verifyEnvelopeCert(device, senderPubkey, envelope)) return;
      if (envelope.id && seenEnvelopeIds.has(envelope.id)) return;
      if (envelope.id) seenEnvelopeIds.add(envelope.id);

      const { type, payload, sent_at: sentAt = 0 } = envelope;
      if (type === "page_card" && payload && payload.sha256) {
        const card = { ...payload, _ts: Number(sentAt || Date.now() / 1000) };
        const merged = [card, ...shelfCards.filter((c) => c.sha256 !== payload.sha256)];
        merged.sort((a, b) => Number(b._ts || b.expires_at || 0) - Number(a._ts || a.expires_at || 0));
        shelfCards = merged;
        await saveCachedCards(shelfCards);
        renderShelfList();
      } else if (type === "remote_ask_result" && payload) {
        const matchesPending = pendingAskRequestId && payload.request_id === pendingAskRequestId;
        const isNewestIdle = !pendingAskRequestId && Number(sentAt) >= latestAskTs;
        if (matchesPending || isNewestIdle) {
          if (matchesPending) pendingAskRequestId = null;
          latestAskTs = Math.max(latestAskTs, Number(sentAt || 0));
          const text = payload.ok
            ? payload.answer
            : `Error from ${device.hostName}: ${payload.error}`;
          askLog.textContent = `Syke (${device.hostName}):\n${text}`;
        }
      }
    } catch {}
  });

  const connectAndSubscribe = async () => {
    try {
      await activeSocket.ensureConnected();
      activeSocket.subscribe("syke-shelf", shelfFilter());
    } catch (err) {
      askLog.textContent = `Relay offline (${err.message}). Cached shelf cards still open when relay returns.`;
    }
  };
  await connectAndSubscribe();

  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible" && activeSocket && pairedDevice) {
      connectAndSubscribe();
    }
  });
  window.addEventListener("online", () => {
    if (activeSocket && pairedDevice) connectAndSubscribe();
  });
}

refreshShelfBtn.addEventListener("click", async () => {
  if (activeSocket && pairedDevice) {
    try {
      await activeSocket.ensureConnected();
      activeSocket.subscribe("syke-shelf", {
        kinds: [1059],
        "#p": [pairedDevice.devicePubkey],
        since: Math.max(0, Math.floor(Date.now() / 1000) - 30 * 86400),
        limit: 200,
      });
    } catch (err) {
      askLog.textContent = `Could not refresh shelf: ${err.message}`;
    }
  }
});

unpairBtn.addEventListener("click", async () => {
  if (!window.confirm("Disconnect this browser and wipe its device key from IndexedDB?")) return;
  if (activeSocket) activeSocket.close();
  await idbClearAll();
  window.location.hash = "";
  window.location.reload();
});

async function sendRemoteAsk() {
  if (!activeSocket || !pairedDevice) return;
  const q = askInput.value.trim();
  if (!q) return;
  askInput.value = "";
  const reqId = crypto.randomUUID ? crypto.randomUUID() : `ask-${Date.now()}`;
  pendingAskRequestId = reqId;
  askLog.textContent = `You → ${pairedDevice.hostName} (E2EE): "${q}"\nWaiting for ${pairedDevice.hostName} to run Syke…`;
  try {
    await activeSocket.ensureConnected();
    wrapAndSendEnvelope(
      activeSocket,
      pairedDevice,
      pairedDevice.hostPubkey,
      "remote_ask",
      { question: q, request_id: reqId },
      3600
    );
  } catch (err) {
    pendingAskRequestId = null;
    askLog.textContent = `Could not send encrypted ask: ${err.message}`;
  }
}

askSendBtn.addEventListener("click", sendRemoteAsk);
askInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter") sendRemoteAsk();
});

// --- Sandbox Messaging ---

window.addEventListener("message", (event) => {
  if (event.source !== sandboxFrame.contentWindow) return;
  const data = event.data || {};
  if (data.type === "syke-sandbox-ready") {
    if (pendingHtml !== null && sandboxFrame.contentWindow) {
      const htmlToRender = pendingHtml;
      pendingHtml = null;
      sandboxFrame.contentWindow.postMessage({ type: "syke-render", html: htmlToRender }, "*");
      statusPanel.style.display = "none";
      sandboxFrame.style.display = "block";
    }
  } else if (data.type === "syke-open-link" && typeof data.href === "string") {
    if (/^https?:\/\//i.test(data.href)) {
      toastHref.href = data.href;
      toastHref.textContent = data.href;
      linkToast.style.display = "flex";
    }
  }
});

toastClose.addEventListener("click", () => (linkToast.style.display = "none"));

copyLinkBtn.addEventListener("click", async () => {
  if (!activeShareUrl) return;
  try {
    await navigator.clipboard.writeText(activeShareUrl);
    copyLinkBtn.textContent = "Copied!";
    setTimeout(() => (copyLinkBtn.textContent = "Copy Share Link"), 1800);
  } catch {
    window.prompt("Copy this private share link:", activeShareUrl);
  }
});

// --- Boot Sequence ---

async function boot() {
  fetch("./version.json")
    .then((r) => (r.ok ? r.json() : null))
    .then((v) => {
      if (v && v.sha) buildSha.textContent = `commit ${v.sha.slice(0, 8)}`;
    })
    .catch(() => {});

  const isIPadOrIOS =
    /iPad|iPhone|iPod/.test(navigator.userAgent) ||
    (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  const isStandalone =
    window.matchMedia("(display-mode: standalone)").matches || Boolean(navigator.standalone);
  if (isIPadOrIOS && !isStandalone) {
    ipadNote.style.display = "block";
  }

  const parsed = parseHashParams(window.location.hash);

  // Mode 1: Browser/iPad Pairing (`#pair=...`)
  if (parsed.pair) {
    panelHeading.textContent = "Pairing this browser with your Mac…";
    panelBody.textContent = "Generating a revocable device key inside this browser's IndexedDB…";
    try {
      const paired = await startBrowserPairing(parsed.pair, ({ sas, hostName }) => {
        sasCode.textContent = sas;
        sasBox.style.display = "block";
        panelHeading.textContent = `Waiting for approval on ${hostName}`;
        panelBody.textContent = `Confirm this exact 6-digit code in your terminal on ${hostName}.`;
      });
      sasBox.style.display = "none";
      history.replaceState(null, "", "#/shelf");
      await activatePairedShelf(paired);
    } catch (err) {
      sasBox.style.display = "none";
      showError("Pairing did not complete", err.message || err);
    }
    return;
  }

  // Mode 2: Private Friend Link (`#b=...&r=...&k=...`) with iOS refresh survival
  let { b, r, k } = parsed;
  if (b && HEX64_RE.test(b)) {
    const storeKey = `syke_blob_${b}`;
    if (k) {
      try {
        sessionStorage.setItem(storeKey, JSON.stringify({ b, r, k }));
      } catch {}
      try {
        history.replaceState(null, "", `#b=${encodeURIComponent(b)}&r=${encodeURIComponent(r)}`);
      } catch {}
    } else {
      try {
        const saved = JSON.parse(sessionStorage.getItem(storeKey) || "null");
        if (saved && saved.k) {
          k = saved.k;
          if (!r && saved.r) r = saved.r;
        }
      } catch {}
    }

    if (!k) {
      showError(
        "Unlock key missing",
        "The unlock key (#k=...) is not present in this link or tab session. Ask the sender for the full link."
      );
      return;
    }
    let relayUrl;
    try {
      relayUrl = normalizeRelayUrl(r);
    } catch (err) {
      showError("Blocked relay URL", err.message);
      return;
    }
    activeShareUrl = `${window.location.origin}${window.location.pathname}#b=${b}&r=${encodeURIComponent(r)}&k=${k}`;
    copyLinkBtn.style.display = "inline-block";
    try {
      await openEncryptedBlob(b, relayUrl, k);
    } catch (err) {
      showError("Could not unlock page", err.message || err);
    }
    return;
  }

  // Mode 3: Paired Personal Shelf (`#/shelf` or default when already paired)
  try {
    const existing = await loadPairedDevice();
    if (existing) {
      await activatePairedShelf(existing);
      return;
    }
  } catch {}
}

boot();
