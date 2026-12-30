// Syke Open-Source Full-Screen Viewer — Paired Pages, Multi-Machine Ask & Isolated Friend Links.
// Zero runtime CDNs. Zero innerHTML. Decrypts locally via WebCrypto inside a null-origin sandbox.

import jsQR from "./vendor/jsqr.mjs";
import {
  BrowserRelaySocket,
  applyMonotonicStreamUpdate,
  base64UrlToUint8Array,
  canonicalMessageType,
  cardKey,
  createEmptyThread,
  decodePairingCode,
  extractInviteCodeFromInput,
  extractPageRefsFromText,
  fetchRelayVapidPublicKey,
  generateThreadId,
  idbClearAll,
  loadAskThreads,
  loadCachedCards,
  loadLastPageId,
  loadPairedDevice,
  loadPeerRoster,
  loadRevokedPubkeys,
  loadSeenIds,
  mergeControlResult,
  mergeRemoteThreadSync,
  mergeRuntimeProposals,
  mergeSavedPages,
  parsePeerCapabilities,
  registerRelayPushSubscription,
  requestPersistentStorage,
  saveAskThreads,
  saveCachedCards,
  saveLastPageId,
  savePeerRoster,
  saveRevokedPubkeys,
  saveSeenIds,
  sendControlAction,
  sendPageDelete,
  sendPeerPing,
  sendTaskCancel,
  sendTaskSteer,
  sendThreadSyncReq,
  startBrowserPairing,
  threadKeyForPeer,
  unregisterRelayPushSubscription,
  unwrapGiftWrapEvent,
  verifyEnvelopeCert,
  verifyOwnerRevocationCert,
  verifyOwnerRosterEvent,
  wrapAndSendEnvelope,
} from "./peer_client.js";

const BLOB_VERSION = 0x01;
const BLOB_AAD = new TextEncoder().encode("syke-blob-v1");
const HEX64_RE = /^[0-9a-f]{64}$/i;
const THEME_KEY = "syke_viewer_theme";
const AUTO_RELOAD_SHA_KEY = "syke_auto_reload_sha";
const UPDATE_CHECK_MIN_INTERVAL_MS = 60_000;
const MAX_PARTIAL_TEXT_CHARS = 16000;
const MAX_PAGE_CARDS_PER_MSG = 6;

// --- DOM References ---
const themeColorMeta = document.getElementById("themeColorMeta");
const mobileBackBtn = document.getElementById("mobileBackBtn");
const barSep = document.getElementById("barSep");
const pageHeading = document.getElementById("pageHeading");
const pageTitle = document.getElementById("pageTitle");
const pageMeta = document.getElementById("pageMeta");
const pageUpdatePill = document.getElementById("pageUpdatePill");
const appUpdatePill = document.getElementById("appUpdatePill");

const friendTrustBtn = document.getElementById("friendTrustBtn");
const copyShareLinkBtn = document.getElementById("copyShareLinkBtn");
const pagesDrawerBtn = document.getElementById("pagesDrawerBtn");
const pagesCountChip = document.getElementById("pagesCountChip");
const askDrawerBtn = document.getElementById("askDrawerBtn");
const askLiveDot = document.getElementById("askLiveDot");
const sharePageBtn = document.getElementById("sharePageBtn");
const removePageBtn = document.getElementById("removePageBtn");
const pwaReloadBtn = document.getElementById("pwaReloadBtn");
const themeToggleBtn = document.getElementById("themeToggleBtn");
const hideChromeBtn = document.getElementById("hideChromeBtn");
const restoreChromeBtn = document.getElementById("restoreChromeBtn");

const cardWrap = document.getElementById("cardWrap");
const cardDot = document.getElementById("cardDot");
const cardEyebrowText = document.getElementById("cardEyebrowText");
const cardHeading = document.getElementById("cardHeading");
const cardBody = document.getElementById("cardBody");
const cardError = document.getElementById("cardError");
const sasBox = document.getElementById("sasBox");
const sasLabel = document.getElementById("sasLabel");
const sasCode = document.getElementById("sasCode");
const sasCancelBtn = document.getElementById("sasCancelBtn");
const iosGuideBox = document.getElementById("iosGuideBox");
const iosStep2Text = document.getElementById("iosStep2Text");
const pairInSafariAnywayBtn = document.getElementById("pairInSafariAnywayBtn");
const qrCtaBox = document.getElementById("qrCtaBox");
const startQrScanBtn = document.getElementById("startQrScanBtn");
const installPwaBtn = document.getElementById("installPwaBtn");
const desktopCtaBox = document.getElementById("desktopCtaBox");
const openLocalSykeLink = document.getElementById("openLocalSykeLink");
const desktopLinkBrowserBtn = document.getElementById("desktopLinkBrowserBtn");
const desktopCopyPageLinkBtn = document.getElementById("desktopCopyPageLinkBtn");
const qrScanBox = document.getElementById("qrScanBox");
const qrVideo = document.getElementById("qrVideo");
const qrCanvas = document.getElementById("qrCanvas");
const qrScanStatus = document.getElementById("qrScanStatus");
const stopQrScanBtn = document.getElementById("stopQrScanBtn");
const handoffBox = document.getElementById("handoffBox");
const openHandoffScanBtn = document.getElementById("openHandoffScanBtn");
const copyPageHandoffBtn = document.getElementById("copyPageHandoffBtn");
const manualCodeDetails = document.getElementById("manualCodeDetails");
const manualCodeSummary = document.getElementById("manualCodeSummary");
const manualCodeGuide = document.getElementById("manualCodeGuide");
const pairCodeInput = document.getElementById("pairCodeInput");
const pairSubmitBtn = document.getElementById("pairSubmitBtn");
const howPrivateDetails = document.getElementById("howPrivateDetails");
const buildShaCard = document.getElementById("buildShaCard");

const sandboxFrame = document.getElementById("sandboxFrame");
const drawerScrim = document.getElementById("drawerScrim");

const pagesDrawer = document.getElementById("pagesDrawer");
const pagesUpdatePill = document.getElementById("pagesUpdatePill");
const syncPagesBtn = document.getElementById("syncPagesBtn");
const pagesReloadBtn = document.getElementById("pagesReloadBtn");
const pagesThemeToggleBtn = document.getElementById("pagesThemeToggleBtn");
const closePagesBtn = document.getElementById("closePagesBtn");
const pagesFilterInput = document.getElementById("pagesFilterInput");
const pagesList = document.getElementById("pagesList");
const pairedFootMeta = document.getElementById("pairedFootMeta");
const pushNotifyBtn = document.getElementById("pushNotifyBtn");
const unpairBtn = document.getElementById("unpairBtn");

const askDrawer = document.getElementById("askDrawer");
const askUpdatePill = document.getElementById("askUpdatePill");
const newThreadBtn = document.getElementById("newThreadBtn");
const pingPeersBtn = document.getElementById("pingPeersBtn");
const clearAskBtn = document.getElementById("clearAskBtn");
const askReloadBtn = document.getElementById("askReloadBtn");
const askThemeToggleBtn = document.getElementById("askThemeToggleBtn");
const closeAskBtn = document.getElementById("closeAskBtn");
const peerPicker = document.getElementById("peerPicker");
const peerPills = document.getElementById("peerPills");
const peerHint = document.getElementById("peerHint");
const contextChipRow = document.getElementById("contextChipRow");
const contextChipLabel = document.getElementById("contextChipLabel");
const contextToggleBtn = document.getElementById("contextToggleBtn");
const askThread = document.getElementById("askThread");
const askInput = document.getElementById("askInput");
const askSendBtn = document.getElementById("askSendBtn");

const trustPopover = document.getElementById("trustPopover");
const closeTrustPopBtn = document.getElementById("closeTrustPopBtn");
const proofSha = document.getElementById("proofSha");
const proofRelay = document.getElementById("proofRelay");
const proofSourceLink = document.getElementById("proofSourceLink");
const proofCommit = document.getElementById("proofCommit");

const linkToast = document.getElementById("linkToast");
const toastHref = document.getElementById("toastHref");
const toastClose = document.getElementById("toastClose");

const mobileTabbar = document.getElementById("mobileTabbar");
const mobileTabPages = document.getElementById("mobileTabPages");
const mobileTabAsk = document.getElementById("mobileTabAsk");
const pagesCountChipMob = document.getElementById("pagesCountChipMob");
const askLiveDotMob = document.getElementById("askLiveDotMob");

// --- Application State ---
let appMode = "home"; // "home" | "pair" | "handoff" | "friend" | "paired"
let sessionGen = 0;
let blobReqGen = 0;
let activeShareUrl = null;
let pendingHtml = null;
let pendingRenderNonce = null;
let renderSeq = 0;

let activeSocket = null;
let pairedDevice = null;
let savedPages = [];
let activeCard = null;
let pendingDeepLinkPageId = null;
let pendingPostPairPageId = null;
let pendingUpdatedCard = null;
let reconnectPairedFn = null;
let pass0FallbackTimer = null;

let seenEnvelopeIds = new Set();
let revokedPubkeys = new Set();
let peerRoster = { rosterSeq: 0, devices: {} };
let peerLiveRttMs = new Map(); // pubkey -> { rttMs, atMs }
let activePingBatch = new Map(); // pingId -> { sentAtMs, targetPk }
let lastThreadSyncByPeerMs = new Map(); // pubkey -> ms
let selectedPeerKey = "auto"; // "auto" | pubkey

let askThreadsState = {
  version: 2,
  activeKey: "auto",
  threads: {
    auto: createEmptyThread(null),
  },
};
let attachPageContext = false;
let activeAskTimers = new Map(); // reqId -> timeoutId
let pendingProposalActions = new Map(); // proposalId -> { label, decision, timerId }
let proposalErrors = new Map(); // proposalId -> error text (in-memory only)
let deferredAskThreadRender = false;
let proposalCardPointerDown = false;
let elapsedTickerId = null;
let deferredInstallPrompt = null;
let pendingPairCode = null;
let activePairAbortController = null;
let loadingRemoteThreadId = null;
let loadingRemoteThreadTimer = null;
let currentBuildSha = "";
let bootBuildSha = "";
let availableUpdateSha = "";
let lastUpdateCheckMs = 0;
let updateCheckInFlight = false;
let qrStream = null;
let qrScanTimer = null;
let lastHiddenAtMs = 0;
let swMessageListenerBound = false;

const ACK_TIMEOUT_MS = 10_000;
const WORKING_TIMEOUT_MS = 180_000;

function isMobileViewport() {
  return window.matchMedia && window.matchMedia("(max-width: 720px)").matches;
}

function isMobileOrTabletDevice() {
  const ua = (typeof navigator !== "undefined" && navigator.userAgent) || "";
  if (/iPad|iPhone|iPod|Android|Mobile|Tablet|Silk|Kindle|IEMobile/i.test(ua)) {
    return true;
  }
  if (
    typeof navigator !== "undefined" &&
    navigator.platform === "MacIntel" &&
    Number(navigator.maxTouchPoints || 0) > 1
  ) {
    return true;
  }
  const hasCoarse = Boolean(
    typeof window !== "undefined" &&
      window.matchMedia &&
      window.matchMedia("(pointer: coarse)").matches
  );
  const hasAnyFine = Boolean(
    typeof window !== "undefined" &&
      window.matchMedia &&
      window.matchMedia("(any-pointer: fine)").matches
  );
  return hasCoarse && !hasAnyFine;
}

function buildLocalSykeUrl(pageId = "") {
  const clean = String(pageId || "").trim();
  if (
    clean &&
    /^[A-Za-z0-9_.-]{6,64}$/.test(clean) &&
    !clean.startsWith(".") &&
    !clean.endsWith(".") &&
    !clean.includes("..")
  ) {
    return `http://127.0.0.1:8765/#page=${encodeURIComponent(clean)}`;
  }
  return "http://127.0.0.1:8765/";
}

function setMobileView(view) {
  const clean = view === "pages" || view === "ask" ? view : "reader";
  document.body.dataset.mobileView = clean;
  if (mobileTabPages) {
    mobileTabPages.classList.toggle("active", clean === "pages" || clean === "reader");
  }
  if (mobileTabAsk) {
    mobileTabAsk.classList.toggle("active", clean === "ask");
  }
  if (mobileBackBtn) {
    mobileBackBtn.hidden = !(appMode === "paired" && clean === "reader" && isMobileViewport());
  }
}

// Keep mobile PWA viewport height & keyboard docking crisp without layout jumps
function syncMobileViewportHeight() {
  if (!isMobileViewport()) {
    document.documentElement.style.removeProperty("--app-h");
    document.body.classList.remove("keyboard-open");
    return;
  }
  const vv = window.visualViewport;
  if (vv) {
    document.documentElement.style.setProperty("--app-h", `${Math.round(vv.height)}px`);
    const keyboardLikely = window.innerHeight - vv.height > 120;
    document.body.classList.toggle("keyboard-open", keyboardLikely);
  }
}

if (window.visualViewport) {
  window.visualViewport.addEventListener("resize", syncMobileViewportHeight);
  window.visualViewport.addEventListener("scroll", syncMobileViewportHeight);
}
window.addEventListener("resize", () => {
  syncMobileViewportHeight();
  setMobileView(document.body.dataset.mobileView || "reader");
});

// --- Theme Management (Night Midnight Void / Day Science-Book Paper) ---

function applyTheme(theme) {
  const clean = theme === "light" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", clean);
  if (themeColorMeta) {
    const bgPrimary = getComputedStyle(document.documentElement)
      .getPropertyValue("--bg-primary")
      .trim();
    if (bgPrimary) {
      themeColorMeta.setAttribute("content", bgPrimary);
    }
  }
  const themeBtns = [themeToggleBtn, pagesThemeToggleBtn, askThemeToggleBtn];
  for (const btn of themeBtns) {
    if (!btn) continue;
    btn.textContent = clean === "light" ? "☾" : "☀";
    btn.title = clean === "light" ? "Switch to dark night theme" : "Switch to light paper theme";
  }
}

function toggleTheme() {
  const cur = document.documentElement.getAttribute("data-theme");
  const next = cur === "light" ? "dark" : "light";
  applyTheme(next);
  try {
    localStorage.setItem(THEME_KEY, next);
  } catch {}
}

function initTheme() {
  let saved = null;
  try {
    saved = localStorage.getItem(THEME_KEY);
  } catch {}
  if (saved === "light" || saved === "dark") {
    applyTheme(saved);
    return;
  }
  // Dark-first Syke identity (#050A14 Midnight Void); 1-click Science-Book Day toggle in top bar
  applyTheme("dark");
}

themeToggleBtn.addEventListener("click", toggleTheme);
if (pagesThemeToggleBtn) pagesThemeToggleBtn.addEventListener("click", toggleTheme);
if (askThemeToggleBtn) askThemeToggleBtn.addEventListener("click", toggleTheme);

// --- Utility Helpers ---

function parseHashParams(rawHash, rawSearch = window.location.search) {
  const clean = (rawHash || "").replace(/^#\/?/, "");
  const qIdx = clean.indexOf("?");
  const routePart = (qIdx >= 0 ? clean.slice(0, qIdx) : clean).trim().toLowerCase();
  const paramStr = qIdx >= 0 ? clean.slice(qIdx + 1) : clean;
  const hParams = new URLSearchParams(paramStr);
  const qParams = new URLSearchParams(rawSearch || "");
  const isAskRoute = routePart === "ask";
  return {
    raw: clean,
    route: routePart,
    ask: isAskRoute,
    q: isAskRoute ? (hParams.get("q") || "").trim() : "",
    title: isAskRoute ? (hParams.get("title") || "").trim() : "",
    url: isAskRoute ? (hParams.get("url") || "").trim() : "",
    thread: isAskRoute ? (hParams.get("thread") || "").trim() : "",
    peer: isAskRoute ? (hParams.get("peer") || "").trim().toLowerCase() : "",
    b: (hParams.get("b") || "").trim().toLowerCase(),
    r: (hParams.get("r") || "").trim(),
    k: (hParams.get("k") || "").trim(),
    pair: (hParams.get("pair") || qParams.get("p") || qParams.get("pair") || "").trim(),
    page: (hParams.get("page") || qParams.get("page") || "").trim(),
  };
}

function formatSharedAskPrefill({ q = "", title = "", url = "" } = {}) {
  const cleanQ = String(q || "").trim();
  const cleanTitle = String(title || "").trim();
  const cleanUrl = String(url || "").trim();
  const meta = [];
  if (cleanTitle && (!cleanQ || !cleanQ.includes(cleanTitle))) {
    meta.push(cleanTitle);
  }
  if (cleanUrl && (!cleanQ || !cleanQ.includes(cleanUrl))) {
    meta.push(cleanUrl);
  }
  let out = "";
  if (cleanQ && meta.length) {
    out = `${cleanQ}\n\n${meta.join("\n")}`;
  } else if (cleanQ) {
    out = cleanQ;
  } else {
    out = meta.join("\n");
  }
  return out.slice(0, 8000);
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

function formatAge(unixSec) {
  const ts = Number(unixSec || 0);
  if (!ts) return "";
  const diff = Math.max(0, Math.floor(Date.now() / 1000) - ts);
  if (diff < 45) return "now";
  if (diff < 3600) return `${Math.floor(diff / 60)}m`;
  if (diff < 86400) return `${Math.floor(diff / 3600)}h`;
  return `${Math.floor(diff / 86400)}d`;
}

function formatClock(unixSec) {
  const d = new Date(Number(unixSec || Math.floor(Date.now() / 1000)) * 1000);
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function normalizeRelayUrl(rParam) {
  if (!rParam) return "https://relay.mysyke.com";
  const pageIsLoopback = ["127.0.0.1", "localhost"].includes(window.location.hostname);
  const raw = /^https?:\/\//i.test(rParam) ? rParam : `https://${rParam}`;
  const u = new URL(raw);
  if (u.protocol !== "https:" && u.protocol !== "http:") {
    throw new Error("Unsupported relay protocol");
  }
  const hostLc = u.hostname.toLowerCase();
  const isHttpLoopbackHost = ["127.0.0.1", "localhost"].includes(hostLc);
  const isAnyLoopbackHost = isHttpLoopbackHost || hostLc === "[::1]" || hostLc === "::1";
  if (u.protocol === "http:") {
    if (!isHttpLoopbackHost || !pageIsLoopback) {
      throw new Error("Refusing insecure http:// relay for non-localhost host");
    }
  } else if (isAnyLoopbackHost && !pageIsLoopback) {
    throw new Error("Refusing loopback relay URL from non-localhost viewer origin");
  }
  return raw.replace(/\/+$/, "");
}

function hostFromUrl(urlStr) {
  try {
    return new URL(urlStr).host;
  } catch {
    return String(urlStr || "");
  }
}

async function copyTextWithFeedback(text, btn, idleLabel, doneLabel = "Copied") {
  try {
    await navigator.clipboard.writeText(text);
    if (btn) {
      btn.textContent = doneLabel;
      setTimeout(() => {
        btn.textContent = idleLabel;
      }, 1700);
    }
    return true;
  } catch {
    window.prompt("Copy this text:", text);
    return false;
  }
}

async function shareOrCopy({
  title = "",
  text = "",
  url = "",
  btn = null,
  idleLabel = "Share",
  copiedLabel = "Copied",
} = {}) {
  const sharePayload = {};
  if (title) sharePayload.title = title;
  if (text) sharePayload.text = text;
  if (url) sharePayload.url = url;
  const fallbackText = url || text;
  if (typeof navigator !== "undefined" && typeof navigator.share === "function") {
    try {
      await navigator.share(sharePayload);
      return "shared";
    } catch (err) {
      if (err && err.name === "AbortError") {
        return "aborted";
      }
    }
  }
  if (fallbackText) {
    await copyTextWithFeedback(fallbackText, btn, idleLabel, copiedLabel);
    return "copied";
  }
  return "noop";
}

function buildIsolatedPageShareUrl(card) {
  if (!card || typeof card !== "object") return "";
  const sha = String(card.sha256 || "").trim().toLowerCase();
  const key = String(card.key_b64url || "").trim();
  const rawRelay = String(card.relay_url || "").trim();
  if (!HEX64_RE.test(sha) || !key || !rawRelay) return "";
  let relayParam = rawRelay;
  try {
    const normalized = normalizeRelayUrl(rawRelay);
    const u = new URL(normalized);
    relayParam =
      u.protocol === "https:" && (!u.pathname || u.pathname === "/") ? u.host : normalized;
  } catch {
    return "";
  }
  return `${window.location.origin}${window.location.pathname}#b=${encodeURIComponent(sha)}&r=${encodeURIComponent(relayParam)}&k=${encodeURIComponent(key)}`;
}

function canShareActivePage() {
  return Boolean(
    appMode === "paired" &&
      activeCard &&
      HEX64_RE.test(String(activeCard.sha256 || "").trim()) &&
      String(activeCard.relay_url || "").trim() &&
      String(activeCard.key_b64url || "").trim()
  );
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
      `Integrity check failed (${digestHex.slice(0, 12)} != ${expectedSha256.slice(0, 12)})`
    );
  }
  const u8 = new Uint8Array(rawBytes);
  if (u8.length < 1 + 12 + 16) throw new Error("Encrypted page data is incomplete");
  if (u8[0] !== BLOB_VERSION) throw new Error(`Unsupported page format: ${u8[0]}`);

  const nonce = u8.slice(1, 13);
  const ciphertext = u8.slice(13);
  const rawKey = b64urlToBytes(keyB64url);
  if (rawKey.length !== 32) throw new Error("Invalid unlock key");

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
    throw new Error("Invalid Syke page envelope");
  }
  const bodyBytes = b64ToBytes(envelope.body);
  const html =
    envelope.encoding === "gzip+base64"
      ? await gunzipToString(bodyBytes)
      : new TextDecoder().decode(bodyBytes);
  return { html, meta: envelope };
}

async function resolveBlobRefPayload(payload) {
  if (!payload || typeof payload !== "object" || !payload._blob_ref) return payload;
  const ref = payload._blob_ref;
  const sha = String(ref.sha256 || "").trim().toLowerCase();
  const relayUrl = normalizeRelayUrl(ref.relay_url || (pairedDevice && pairedDevice.relayHttp));
  const key = String(ref.key_b64url || "").trim();
  if (!HEX64_RE.test(sha) || !key) {
    throw new Error("Invalid overflow payload reference");
  }
  let resp = await fetch(`${relayUrl}/blob/${sha}`, { mode: "cors", credentials: "omit" });
  if (resp.status === 404) {
    resp = await fetch(`${relayUrl}/${sha}`, { mode: "cors", credentials: "omit" });
  }
  if (!resp.ok) {
    throw new Error(`Could not fetch full answer (HTTP ${resp.status})`);
  }
  const rawBuf = await resp.arrayBuffer();
  const { html: jsonText } = await decryptSykeBlob(rawBuf, sha, key);
  return JSON.parse(jsonText);
}

// --- Safe DOM Markdown Renderer (STRICTLY ZERO innerHTML) ---

function parseSafeHttpHref(rawUrl) {
  const trimmed = String(rawUrl || "").trim();
  if (!trimmed || !/^https?:\/\//i.test(trimmed)) return null;
  try {
    const u = new URL(trimmed);
    if (u.protocol === "https:" || u.protocol === "http:") {
      return u.href;
    }
  } catch {}
  return null;
}

function appendInlineFormatted(parent, text, { allowLinks = true } = {}) {
  const src = String(text || "");
  const tokenRe =
    /(`[^`\n]+`|\*\*(?:`[^`\n]+`|[^*\n])+?\*\*|\[[^\]\n]+\]\(https?:\/\/[^\s)]+\)|\*(?!\s)(?:[^*\n]*?[^\s*\n])\*)/g;
  let lastIdx = 0;
  let match;
  while ((match = tokenRe.exec(src)) !== null) {
    if (match.index > lastIdx) {
      parent.appendChild(document.createTextNode(src.slice(lastIdx, match.index)));
    }
    const tok = match[0];
    if (tok.startsWith("`") && tok.endsWith("`")) {
      const code = document.createElement("code");
      code.textContent = tok.slice(1, -1);
      parent.appendChild(code);
    } else if (tok.startsWith("**") && tok.endsWith("**")) {
      const strong = document.createElement("strong");
      appendInlineFormatted(strong, tok.slice(2, -2), { allowLinks });
      parent.appendChild(strong);
    } else if (allowLinks && tok.startsWith("[")) {
      const linkMatch = tok.match(/^\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)$/);
      const safeHref = linkMatch ? parseSafeHttpHref(linkMatch[2]) : null;
      if (linkMatch && safeHref) {
        const a = document.createElement("a");
        a.href = safeHref;
        a.target = "_blank";
        a.rel = "noopener noreferrer";
        appendInlineFormatted(a, linkMatch[1], { allowLinks: false });
        parent.appendChild(a);
      } else {
        parent.appendChild(document.createTextNode(tok));
      }
    } else if (tok.startsWith("*") && tok.endsWith("*") && tok.length >= 3) {
      const em = document.createElement("em");
      appendInlineFormatted(em, tok.slice(1, -1), { allowLinks });
      parent.appendChild(em);
    } else {
      parent.appendChild(document.createTextNode(tok));
    }
    lastIdx = match.index + tok.length;
  }
  if (lastIdx < src.length) {
    parent.appendChild(document.createTextNode(src.slice(lastIdx)));
  }
}

function renderSafeMarkdown(container, rawText) {
  container.textContent = "";
  const lines = String(rawText || "").replace(/\r\n/g, "\n").split("\n");
  let i = 0;
  let listEl = null;
  let listTag = null;
  let blockquoteEl = null;

  const flushList = () => {
    if (listEl) {
      container.appendChild(listEl);
      listEl = null;
      listTag = null;
    }
  };

  const flushBlockquote = () => {
    if (blockquoteEl) {
      container.appendChild(blockquoteEl);
      blockquoteEl = null;
    }
  };

  const flushBlocks = () => {
    flushList();
    flushBlockquote();
  };

  while (i < lines.length) {
    const line = lines[i];

    // Fenced code block
    if (line.trim().startsWith("```")) {
      flushBlocks();
      const codeLines = [];
      i += 1;
      while (i < lines.length && !lines[i].trim().startsWith("```")) {
        codeLines.push(lines[i]);
        i += 1;
      }
      const pre = document.createElement("pre");
      const code = document.createElement("code");
      code.textContent = codeLines.join("\n");
      pre.appendChild(code);
      container.appendChild(pre);
      i += 1;
      continue;
    }

    const trimmed = line.trim();
    if (!trimmed) {
      flushBlocks();
      i += 1;
      continue;
    }

    // Horizontal rule
    if (/^(?:-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
      flushBlocks();
      container.appendChild(document.createElement("hr"));
      i += 1;
      continue;
    }

    // Blockquote
    const bqMatch = trimmed.match(/^>\s?(.*)$/);
    if (bqMatch) {
      flushList();
      if (!blockquoteEl) {
        blockquoteEl = document.createElement("blockquote");
      }
      if (bqMatch[1]) {
        const p = document.createElement("p");
        appendInlineFormatted(p, bqMatch[1]);
        blockquoteEl.appendChild(p);
      }
      i += 1;
      continue;
    }

    // Headings
    const hMatch = trimmed.match(/^#{1,4}\s+(.+)$/);
    if (hMatch) {
      flushBlocks();
      const h3 = document.createElement("h3");
      appendInlineFormatted(h3, hMatch[1]);
      container.appendChild(h3);
      i += 1;
      continue;
    }

    // Unordered bullets
    const ulMatch = trimmed.match(/^[-*•]\s+(.+)$/);
    if (ulMatch) {
      flushBlockquote();
      if (listTag !== "ul") {
        flushList();
        listEl = document.createElement("ul");
        listTag = "ul";
      }
      const li = document.createElement("li");
      appendInlineFormatted(li, ulMatch[1]);
      listEl.appendChild(li);
      i += 1;
      continue;
    }

    // Ordered list
    const olMatch = trimmed.match(/^\d+\.\s+(.+)$/);
    if (olMatch) {
      flushBlockquote();
      if (listTag !== "ol") {
        flushList();
        listEl = document.createElement("ol");
        listTag = "ol";
      }
      const li = document.createElement("li");
      appendInlineFormatted(li, olMatch[1]);
      listEl.appendChild(li);
      i += 1;
      continue;
    }

    // Plain paragraph
    flushBlocks();
    const p = document.createElement("p");
    appendInlineFormatted(p, line);
    container.appendChild(p);
    i += 1;
  }
  flushBlocks();
}

// --- Mode & Surface Helpers ---

function updateRemovePageBtnVisibility() {
  if (removePageBtn) {
    removePageBtn.hidden = !(appMode === "paired" && Boolean(activeCard));
  }
  if (sharePageBtn) {
    sharePageBtn.hidden = !canShareActivePage();
  }
}

function setAppMode(mode) {
  appMode = mode;
  document.body.dataset.mode = mode;

  const isFriend = mode === "friend";
  const isPaired = mode === "paired";

  // Hard isolation: Paired drawers & buttons NEVER show in Friend Link mode
  pagesDrawerBtn.hidden = !isPaired;
  askDrawerBtn.hidden = !isPaired;
  pagesDrawer.hidden = !isPaired;
  askDrawer.hidden = !isPaired;
  updateRemovePageBtnVisibility();
  if (mobileTabbar) mobileTabbar.hidden = !isPaired;
  if (mobileBackBtn) mobileBackBtn.hidden = true;
  if (isPaired) {
    setMobileView(document.body.dataset.mobileView || "reader");
  } else {
    delete document.body.dataset.mobileView;
  }

  friendTrustBtn.hidden = !isFriend;
  copyShareLinkBtn.hidden = !isFriend;
  if (!isFriend) {
    trustPopover.hidden = true;
    friendTrustBtn.setAttribute("aria-expanded", "false");
  }

  hideChromeBtn.hidden = !(isFriend || isPaired);
}

function showCard({ eyebrow = "Private Reader", dotState = "", heading = "Syke.", body = "", error = "" }) {
  cardWrap.hidden = false;
  sandboxFrame.style.display = "none";
  cardEyebrowText.textContent = eyebrow;
  cardDot.className = dotState ? `dot dot-${dotState}` : "dot";
  cardHeading.textContent = heading;
  cardBody.textContent = "";
  appendInlineFormatted(cardBody, String(body || ""));
  if (error) {
    cardError.textContent = String(error);
    cardError.hidden = false;
  } else {
    cardError.textContent = "";
    cardError.hidden = true;
  }
}

function setHeaderPageInfo(title, meta = "") {
  if (title) {
    barSep.hidden = false;
    pageHeading.hidden = false;
    pageTitle.textContent = title;
    pageMeta.textContent = meta;
    document.title = `${title} — Syke.`;
  } else {
    barSep.hidden = true;
    pageHeading.hidden = true;
    pageTitle.textContent = "";
    pageMeta.textContent = "";
    document.title = "Syke.";
  }
}

function stopQrScanner() {
  if (qrScanTimer) {
    clearInterval(qrScanTimer);
    qrScanTimer = null;
  }
  if (qrStream) {
    for (const track of qrStream.getTracks()) {
      try {
        track.stop();
      } catch {}
    }
    qrStream = null;
  }
  if (qrVideo) {
    try {
      qrVideo.srcObject = null;
    } catch {}
  }
  if (qrScanBox) qrScanBox.hidden = true;
}

function hideAllCardSubBoxes() {
  stopQrScanner();
  sasBox.hidden = true;
  iosGuideBox.hidden = true;
  qrCtaBox.hidden = true;
  desktopCtaBox.hidden = true;
  desktopCopyPageLinkBtn.hidden = true;
  qrScanBox.hidden = true;
  handoffBox.hidden = true;
  manualCodeDetails.hidden = true;
  manualCodeDetails.open = false;
  manualCodeGuide.hidden = true;
  howPrivateDetails.hidden = true;
}

function showUnpairedControls({ pageId = null, openManualOnDesktop = true } = {}) {
  if (!isMobileOrTabletDevice()) {
    qrCtaBox.hidden = true;
    handoffBox.hidden = true;
    iosGuideBox.hidden = true;
    desktopCtaBox.hidden = false;
    openLocalSykeLink.href = buildLocalSykeUrl(pageId);
    desktopCopyPageLinkBtn.hidden = !pageId;
    manualCodeSummary.textContent = "Link this browser with a pairing code";
    manualCodeGuide.hidden = false;
    manualCodeDetails.hidden = false;
    manualCodeDetails.open = Boolean(openManualOnDesktop);
    return;
  }
  desktopCtaBox.hidden = true;
  desktopCopyPageLinkBtn.hidden = true;
  manualCodeSummary.textContent = "Enter pairing code manually";
  manualCodeGuide.hidden = true;
  manualCodeDetails.hidden = false;
  manualCodeDetails.open = false;
  if (pageId) {
    handoffBox.hidden = false;
    qrCtaBox.hidden = true;
  } else {
    qrCtaBox.hidden = false;
    handoffBox.hidden = true;
  }
}

function clearLoadingRemoteThread() {
  loadingRemoteThreadId = null;
  if (loadingRemoteThreadTimer) {
    clearTimeout(loadingRemoteThreadTimer);
    loadingRemoteThreadTimer = null;
  }
}

function teardownSession() {
  sessionGen += 1;
  blobReqGen += 1;
  if (activePairAbortController) {
    try {
      activePairAbortController.abort();
    } catch {}
    activePairAbortController = null;
  }
  clearLoadingRemoteThread();
  if (activeSocket) {
    activeSocket.close();
    activeSocket = null;
  }
  reconnectPairedFn = null;
  if (pass0FallbackTimer) {
    clearTimeout(pass0FallbackTimer);
    pass0FallbackTimer = null;
  }
  for (const t of activeAskTimers.values()) clearTimeout(t);
  activeAskTimers.clear();
  for (const rec of pendingProposalActions.values()) {
    if (rec && rec.timerId) clearTimeout(rec.timerId);
  }
  pendingProposalActions.clear();
  proposalErrors.clear();
  deferredAskThreadRender = false;
  proposalCardPointerDown = false;
  if (elapsedTickerId) {
    clearInterval(elapsedTickerId);
    elapsedTickerId = null;
  }
  activePingBatch.clear();
  peerLiveRttMs.clear();
  lastThreadSyncByPeerMs.clear();
  pairedDevice = null;
  activeCard = null;
  activeShareUrl = null;
  updateRemovePageBtnVisibility();
  pendingDeepLinkPageId = null;
  pendingPostPairPageId = null;
  pendingUpdatedCard = null;
  pendingHtml = null;
  pendingRenderNonce = null;
  pageUpdatePill.hidden = true;
  linkToast.hidden = true;
  document.body.classList.remove("chrome-hidden");
  closeAllOverlays();
  hideAllCardSubBoxes();
  setHeaderPageInfo("");
}

function generateSandboxNonce() {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  if (typeof crypto !== "undefined" && typeof crypto.getRandomValues === "function") {
    const bytes = new Uint8Array(16);
    crypto.getRandomValues(bytes);
    return toHex(bytes);
  }
  return `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}${Math.random().toString(36).slice(2)}`.slice(
    0,
    36
  );
}

function deliverHtmlToSandbox(html) {
  const nonce = generateSandboxNonce();
  pendingHtml = html;
  pendingRenderNonce = nonce;
  renderSeq += 1;
  sandboxFrame.style.display = "block";
  sandboxFrame.src = `./sandbox/frame.html?r=${renderSeq}&n=${encodeURIComponent(nonce)}`;
}

async function openEncryptedBlob(b, relayUrl, k, { isFriend = false, card = null } = {}) {
  const mySession = sessionGen;
  const myBlobReq = ++blobReqGen;
  pendingUpdatedCard = null;
  pageUpdatePill.hidden = true;
  hideAllCardSubBoxes();
  showCard({
    eyebrow: "Unlocking locally",
    dotState: "warn",
    heading: (card && card.title) || "Opening private page…",
    body: "Decrypting on your device.",
  });

  let resp = await fetch(`${relayUrl}/blob/${b}`, { mode: "cors", credentials: "omit" });
  if (mySession !== sessionGen || myBlobReq !== blobReqGen) return;
  if (resp.status === 404) {
    resp = await fetch(`${relayUrl}/${b}`, { mode: "cors", credentials: "omit" });
    if (mySession !== sessionGen || myBlobReq !== blobReqGen) return;
  }
  if (!resp.ok) {
    throw new Error(`This page is no longer available on the drop-box (HTTP ${resp.status}).`);
  }
  const rawBuf = await resp.arrayBuffer();
  if (mySession !== sessionGen || myBlobReq !== blobReqGen) return;
  const { html, meta } = await decryptSykeBlob(rawBuf, b, k);
  if (mySession !== sessionGen || myBlobReq !== blobReqGen) return;

  const resolvedTitle = (card && card.title) || meta.title || "Untitled Page";
  const machine = (card && card.source_machine) || meta.source_machine || "";
  const age = card && card._ts ? formatAge(card._ts) : "";
  const metaLabel = isFriend ? "" : [machine, age].filter(Boolean).join(" · ");

  setHeaderPageInfo(resolvedTitle, metaLabel);

  if (isFriend) {
    proofSha.textContent = b;
    proofRelay.textContent = hostFromUrl(relayUrl);
    if (currentBuildSha) {
      proofCommit.textContent = currentBuildSha.slice(0, 8);
      proofSourceLink.href = `https://github.com/saxenauts/syke/tree/${currentBuildSha}/viewer`;
    }
  }

  deliverHtmlToSandbox(html);
}

// --- Drawer & Popover Controls ---

function closeAllOverlays() {
  pagesDrawer.classList.remove("open");
  askDrawer.classList.remove("open");
  drawerScrim.classList.remove("open");
  pagesDrawerBtn.classList.remove("btn-active");
  askDrawerBtn.classList.remove("btn-active");
  pagesDrawerBtn.setAttribute("aria-expanded", "false");
  askDrawerBtn.setAttribute("aria-expanded", "false");
  trustPopover.hidden = true;
  friendTrustBtn.setAttribute("aria-expanded", "false");
  if (appMode === "paired") setMobileView("reader");
}

function togglePagesDrawer(forceOpen = null) {
  if (appMode !== "paired") return;
  const open = forceOpen !== null ? forceOpen : !pagesDrawer.classList.contains("open");
  closeAllOverlays();
  if (open) {
    pagesDrawer.classList.add("open");
    drawerScrim.classList.add("open");
    pagesDrawerBtn.classList.add("btn-active");
    pagesDrawerBtn.setAttribute("aria-expanded", "true");
    setMobileView("pages");
    if (!isMobileViewport()) pagesFilterInput.focus();
  }
}

function toggleAskDrawer(forceOpen = null, { skipSync = false } = {}) {
  if (appMode !== "paired") return;
  const open = forceOpen !== null ? forceOpen : !askDrawer.classList.contains("open");
  closeAllOverlays();
  if (open) {
    askDrawer.classList.add("open");
    drawerScrim.classList.add("open");
    askDrawerBtn.classList.add("btn-active");
    askDrawerBtn.setAttribute("aria-expanded", "true");
    setMobileView("ask");
    renderPeerPicker();
    renderAskContextChip();
    renderAskThread({ forceScrollBottom: true });
    probeAllPeers();
    if (!skipSync) {
      requestThreadSyncForActiveTarget({ force: true });
    }
    if (!isMobileViewport()) askInput.focus();
  }
}

pagesDrawerBtn.addEventListener("click", () => togglePagesDrawer());
askDrawerBtn.addEventListener("click", () => toggleAskDrawer());
closePagesBtn.addEventListener("click", closeAllOverlays);
closeAskBtn.addEventListener("click", closeAllOverlays);
drawerScrim.addEventListener("click", closeAllOverlays);

if (mobileBackBtn) {
  mobileBackBtn.addEventListener("click", () => togglePagesDrawer(true));
}
if (mobileTabPages) {
  mobileTabPages.addEventListener("click", () => {
    if (document.body.dataset.mobileView === "pages" && activeCard) {
      closeAllOverlays();
    } else {
      togglePagesDrawer(true);
    }
  });
}
if (mobileTabAsk) {
  mobileTabAsk.addEventListener("click", () => toggleAskDrawer(true));
}

hideChromeBtn.addEventListener("click", () => {
  closeAllOverlays();
  document.body.classList.add("chrome-hidden");
});

restoreChromeBtn.addEventListener("click", () => {
  document.body.classList.remove("chrome-hidden");
});

friendTrustBtn.addEventListener("click", () => {
  if (appMode !== "friend") return;
  const opening = trustPopover.hidden;
  trustPopover.hidden = !opening;
  friendTrustBtn.setAttribute("aria-expanded", String(opening));
});

closeTrustPopBtn.addEventListener("click", () => {
  trustPopover.hidden = true;
  friendTrustBtn.setAttribute("aria-expanded", "false");
});

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    if (document.body.classList.contains("chrome-hidden")) {
      document.body.classList.remove("chrome-hidden");
    } else {
      closeAllOverlays();
    }
  }
});

// --- Paired Pages Rendering & Deep-Link Handling ---

function findCardByPageId(pageId) {
  const needle = String(pageId || "").trim().toLowerCase();
  if (!needle) return null;
  return (
    savedPages.find(
      (c) =>
        cardKey(c).toLowerCase() === needle ||
        String(c.sha256 || "").toLowerCase().startsWith(needle)
    ) || null
  );
}

async function openSavedPageCard(card, { updateHash = true, closeDrawer = true } = {}) {
  if (!card || !card.sha256 || !card.key_b64url) return;
  activeCard = card;
  pendingDeepLinkPageId = null;
  updateRemovePageBtnVisibility();
  const pid = cardKey(card);
  await saveLastPageId(pid);
  if (updateHash) {
    replaceHashSilently(`#page=${encodeURIComponent(pid)}`);
  }
  if (closeDrawer) closeAllOverlays();
  renderPagesList();
  renderAskContextChip();
  renderPeerPicker();
  try {
    await openEncryptedBlob(
      card.sha256,
      normalizeRelayUrl(card.relay_url || (pairedDevice && pairedDevice.relayHttp)),
      card.key_b64url,
      { isFriend: false, card }
    );
  } catch (err) {
    showCard({
      eyebrow: "Could not open page",
      dotState: "err",
      heading: card.title || "Page unavailable",
      body: "Try syncing your pages or re-saving the file from your paired machine.",
      error: err.message || String(err),
    });
  }
}

function openPageByIdFromChat(pageId) {
  const cleanId = String(pageId || "").trim().toLowerCase();
  if (!cleanId) return;
  const match = findCardByPageId(cleanId);
  if (match) {
    openSavedPageCard(match, { updateHash: true, closeDrawer: true });
    return;
  }
  pendingDeepLinkPageId = cleanId;
  replaceHashSilently(`#page=${encodeURIComponent(cleanId)}`);
  closeAllOverlays();
  hideAllCardSubBoxes();
  showCard({
    eyebrow: "Syncing page",
    dotState: "warn",
    heading: "Fetching your saved page…",
    body: "Checking your encrypted drop-box for this saved page.",
  });
  if (reconnectPairedFn) {
    reconnectPairedFn({ forceReconnect: false });
  }
}

function getAllPairedPeerPubkeys() {
  const seen = new Set();
  const out = [];
  const selfPk = String((pairedDevice && pairedDevice.devicePubkey) || "").toLowerCase();
  const add = (raw) => {
    const lc = String(raw || "").trim().toLowerCase();
    if (!lc || lc === selfPk || revokedPubkeys.has(lc) || seen.has(lc)) return;
    seen.add(lc);
    out.push(lc);
  };
  const devices = (peerRoster && peerRoster.devices) || {};
  for (const [pk, info] of Object.entries(devices)) {
    add((info && typeof info === "object" && info.pubkey) || pk);
  }
  if (pairedDevice && pairedDevice.hostPubkey) {
    add(pairedDevice.hostPubkey);
  }
  return out;
}

async function evictSavedPageLocally(targetId, targetSha = "") {
  const mySession = sessionGen;
  const cleanId = String(targetId || "").trim().toLowerCase();
  const cleanSha = String(targetSha || "").trim().toLowerCase();
  if (!cleanId && !cleanSha) return false;

  const matchesTarget = (c) =>
    Boolean(
      c &&
        ((cleanSha && String(c.sha256 || "").toLowerCase() === cleanSha) ||
          (cleanId && cardKey(c).toLowerCase() === cleanId))
    );

  const removedIdx = savedPages.findIndex(matchesTarget);
  const wasActive = Boolean(activeCard && matchesTarget(activeCard));

  if (pendingUpdatedCard && matchesTarget(pendingUpdatedCard)) {
    pendingUpdatedCard = null;
    pageUpdatePill.hidden = true;
  }
  if (
    pendingDeepLinkPageId &&
    ((cleanId && pendingDeepLinkPageId.toLowerCase() === cleanId) ||
      (cleanSha && cleanSha.startsWith(pendingDeepLinkPageId.toLowerCase())))
  ) {
    pendingDeepLinkPageId = null;
  }

  savedPages = savedPages.filter((c) => !matchesTarget(c));
  await saveCachedCards(savedPages);
  if (mySession !== sessionGen) return false;

  renderPagesList();
  if (askDrawer.classList.contains("open")) {
    renderAskThread();
  }

  if (wasActive) {
    activeCard = null;
    pendingUpdatedCard = null;
    pageUpdatePill.hidden = true;
    blobReqGen += 1;
    pendingHtml = null;
    pendingRenderNonce = null;

    const now = Math.floor(Date.now() / 1000);
    const remaining = savedPages.filter((c) => !c.expires_at || Number(c.expires_at) > now);
    if (remaining.length > 0) {
      const nextIdx = removedIdx >= 0 ? Math.min(removedIdx, remaining.length - 1) : 0;
      openSavedPageCard(remaining[nextIdx], { updateHash: true, closeDrawer: false });
    } else {
      attachPageContext = false;
      await saveLastPageId("");
      if (mySession !== sessionGen) return false;
      sandboxFrame.style.display = "none";
      sandboxFrame.src = "about:blank";
      replaceHashSilently(`${window.location.pathname}#/pages`);
      updateRemovePageBtnVisibility();
      renderAskContextChip();
      renderPeerPicker();
      const devName = (pairedDevice && pairedDevice.deviceName) || "Browser";
      setHeaderPageInfo("Saved pages", devName);
      hideAllCardSubBoxes();
      howPrivateDetails.hidden = false;
      showCard({
        eyebrow: `Linked · ${devName}`,
        dotState: "live",
        heading: "Ready for your pages.",
        body: "Save any HTML page on a paired machine with `syke page save ./index.html`, or open Ask Syke.",
      });
    }
  } else {
    updateRemovePageBtnVisibility();
  }

  return removedIdx >= 0 || wasActive;
}

async function removeSavedPage(pageId) {
  if (appMode !== "paired") return false;
  const card = findCardByPageId(pageId);
  if (!card) return false;
  const cid = cardKey(card);
  const sha = String(card.sha256 || "");
  const title = String(card.title || "Untitled");
  if (
    !window.confirm(
      `Remove "${title}" from Syke across your devices?\n\nYour original file on disk stays untouched.`
    )
  ) {
    return false;
  }

  await evictSavedPageLocally(cid, sha);
  const pairedState = pairedDevice
    ? { ...pairedDevice, peers: getAllPairedPeerPubkeys() }
    : null;
  if (pairedState) {
    await sendPageDelete(activeSocket, pairedState, cid, sha);
  }
  return true;
}

if (sharePageBtn) {
  sharePageBtn.addEventListener("click", async () => {
    if (!canShareActivePage()) return;
    const shareUrl = buildIsolatedPageShareUrl(activeCard);
    if (!shareUrl) return;
    const title = String(activeCard.title || "Syke page").trim() || "Syke page";
    const confirmed = window.confirm(
      `Share an isolated encrypted link to "${title}"?\n\nAnyone with this link can read ONLY this encrypted page — zero access to your machines, database, or other pages.`
    );
    if (!confirmed) return;
    await shareOrCopy({
      title,
      url: shareUrl,
      btn: sharePageBtn,
      idleLabel: "Share",
      copiedLabel: "Link copied",
    });
  });
}

if (removePageBtn) {
  removePageBtn.addEventListener("click", () => {
    if (appMode !== "paired" || !activeCard) return;
    removeSavedPage(cardKey(activeCard));
  });
}

function renderPagesList() {
  const now = Math.floor(Date.now() / 1000);
  const activeCards = savedPages.filter((c) => !c.expires_at || Number(c.expires_at) > now);
  pagesCountChip.textContent = String(activeCards.length);
  if (pagesCountChipMob) pagesCountChipMob.textContent = String(activeCards.length);

  const query = (pagesFilterInput.value || "").trim().toLowerCase();
  const filtered = query
    ? activeCards.filter((c) => {
        const hay = `${c.title || ""} ${c.source_machine || ""} ${cardKey(c)}`.toLowerCase();
        return hay.includes(query);
      })
    : activeCards;

  pagesList.textContent = "";
  if (!filtered.length) {
    const empty = document.createElement("div");
    empty.className = "pages-empty";
    appendInlineFormatted(
      empty,
      activeCards.length
        ? "No pages match that filter."
        : "No saved pages yet. Run `syke page save ./index.html` on any paired machine and it will appear here automatically."
    );
    pagesList.appendChild(empty);
    return;
  }

  const activeId = activeCard ? cardKey(activeCard) : "";
  for (const card of filtered) {
    const cid = cardKey(card);
    const row = document.createElement("div");
    row.className = cid && cid === activeId ? "page-row active" : "page-row";

    const mainBtn = document.createElement("button");
    mainBtn.className = "page-row-main";
    const titleEl = document.createElement("span");
    titleEl.className = "page-row-title";
    titleEl.textContent = String(card.title || "Untitled");

    const subEl = document.createElement("span");
    subEl.className = "page-row-sub";
    const machine = String(card.source_machine || "Machine");
    const age = formatAge(card._ts);
    const statusText = card.cached === false ? `on ${machine}` : "sleep-safe";
    subEl.textContent = [machine, age, statusText].filter(Boolean).join(" · ");

    mainBtn.appendChild(titleEl);
    mainBtn.appendChild(subEl);
    mainBtn.addEventListener("click", () => openSavedPageCard(card));

    const copyBtn = document.createElement("button");
    copyBtn.className = "btn btn-ghost page-row-copy";
    copyBtn.textContent = "Copy";
    copyBtn.title = "Copy key-free #page link for your devices";
    copyBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      const url = `${window.location.origin}${window.location.pathname}#page=${encodeURIComponent(cid)}`;
      copyTextWithFeedback(url, copyBtn, "Copy", "Copied");
    });

    const removeBtn = document.createElement("button");
    removeBtn.type = "button";
    removeBtn.className = "btn page-row-remove";
    removeBtn.textContent = "×";
    removeBtn.title = `Remove "${String(card.title || "Untitled")}" across your devices`;
    removeBtn.setAttribute("aria-label", `Remove ${String(card.title || "Untitled")}`);
    removeBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      removeSavedPage(cid);
    });

    row.appendChild(mainBtn);
    row.appendChild(copyBtn);
    row.appendChild(removeBtn);
    pagesList.appendChild(row);
  }
}

pagesFilterInput.addEventListener("input", renderPagesList);

pageUpdatePill.addEventListener("click", () => {
  if (pendingUpdatedCard) {
    openSavedPageCard(pendingUpdatedCard, { updateHash: true, closeDrawer: false });
  }
});

// --- Multi-Machine Peer Roster & 2s Live Ping ---

function isBrowserOs(osName) {
  const os = String(osName || "").toLowerCase();
  return ["browser", "ipad", "iphone", "ios", "android", "macintel"].some((m) => os.includes(m));
}

function getAskablePeers() {
  const list = [];
  const devices = (peerRoster && peerRoster.devices) || {};
  for (const [pk, info] of Object.entries(devices)) {
    const lc = String(pk).toLowerCase();
    if (!info || typeof info !== "object") continue;
    if (pairedDevice && lc === String(pairedDevice.devicePubkey || "").toLowerCase()) continue;
    if (revokedPubkeys.has(lc)) continue;
    const caps = parsePeerCapabilities(info.capabilities);
    const browserLike = isBrowserOs(info.os) || isBrowserOs(info.name);
    if (caps.remote_ask === false || (caps.remote_ask === undefined && browserLike)) continue;
    list.push({
      pubkey: lc,
      name: String(info.name || lc.slice(0, 12)),
      os: String(info.os || "unknown"),
      capabilities: caps,
      last_seen_at: Number(info.last_seen_at || 0),
      active_projects: Array.isArray(info.active_projects) ? info.active_projects : [],
    });
  }
  // Ensure initial pairing host is always present if not revoked
  if (pairedDevice && pairedDevice.hostPubkey) {
    const hpk = String(pairedDevice.hostPubkey).toLowerCase();
    if (!revokedPubkeys.has(hpk) && !list.some((p) => p.pubkey === hpk)) {
      const hostInfo = devices[hpk];
      const hostCaps = parsePeerCapabilities(hostInfo && hostInfo.capabilities);
      list.push({
        pubkey: hpk,
        name: pairedDevice.hostName || hpk.slice(0, 12),
        os: "unknown",
        capabilities: hostCaps,
        last_seen_at: 0,
        active_projects: [],
      });
    }
  }
  list.sort((a, b) => a.name.localeCompare(b.name));
  return list;
}

function peerSupportsSteer(pubkey) {
  const lc = String(pubkey || "").trim().toLowerCase();
  if (!lc) return false;
  const info = peerRoster && peerRoster.devices && peerRoster.devices[lc];
  const caps =
    info && info.capabilities && typeof info.capabilities === "object" ? info.capabilities : null;
  return Boolean(caps && caps.steer === true);
}

function peerSupportsRuntimeControl(pubkey) {
  const lc = String(pubkey || "").trim().toLowerCase();
  if (!lc) return false;
  const info = peerRoster && peerRoster.devices && peerRoster.devices[lc];
  const caps =
    info && info.capabilities && typeof info.capabilities === "object" ? info.capabilities : null;
  return Boolean(caps && caps.runtime_control === true);
}

function isPeerAwake(pubkey) {
  const rec = peerLiveRttMs.get(pubkey);
  if (!rec) return false;
  return Date.now() - rec.atMs < 90_000;
}

function pickAutoTargetPeer(thread = null) {
  const peers = getAskablePeers();
  if (!peers.length) return null;
  const awake = peers.filter((p) => isPeerAwake(p.pubkey));

  // Keep Auto sticky to a thread's initial answering machine unless it is asleep while another is awake
  if (thread && thread.stickyPeerPubkey) {
    const stickyPeer = peers.find((p) => p.pubkey === thread.stickyPeerPubkey);
    if (stickyPeer && (isPeerAwake(stickyPeer.pubkey) || awake.length === 0)) {
      return stickyPeer;
    }
  }

  // Prefer the creator machine of the currently open page if it is awake
  const pageAuthor = String((activeCard && activeCard.source_machine) || "").toLowerCase();
  if (pageAuthor) {
    const authorAwake = awake.find(
      (p) => p.name.toLowerCase() === pageAuthor || pageAuthor.includes(p.name.toLowerCase())
    );
    if (authorAwake) return authorAwake;
  }

  // Next, pick fastest awake machine
  if (awake.length) {
    awake.sort(
      (a, b) =>
        (peerLiveRttMs.get(a.pubkey)?.rttMs ?? 9999) -
        (peerLiveRttMs.get(b.pubkey)?.rttMs ?? 9999)
    );
    return awake[0];
  }

  // Fallback when all machines appear asleep: creator machine or most recently seen machine
  if (pageAuthor) {
    const authorMatch = peers.find(
      (p) => p.name.toLowerCase() === pageAuthor || pageAuthor.includes(p.name.toLowerCase())
    );
    if (authorMatch) return authorMatch;
  }
  peers.sort((a, b) => Number(b.last_seen_at || 0) - Number(a.last_seen_at || 0));
  return peers[0];
}

function updateLiveDotIndicator() {
  const peers = getAskablePeers();
  const anyAwake = peers.some((p) => isPeerAwake(p.pubkey));
  const cls = anyAwake ? "dot dot-live" : "dot";
  askLiveDot.className = cls;
  if (askLiveDotMob) askLiveDotMob.className = cls;
}

function updatePairedFootMeta() {
  if (!pairedDevice) return;
  const machineCount = getAskablePeers().length;
  const label = machineCount === 1 ? "1 machine paired" : `${machineCount} machines paired`;
  pairedFootMeta.textContent = `${pairedDevice.deviceName || "Browser"} · ${label}`;
}

function getActiveThreadKey() {
  return threadKeyForPeer(selectedPeerKey);
}

function getOrCreateThread(threadKey) {
  const key = threadKeyForPeer(threadKey);
  if (!askThreadsState.threads || typeof askThreadsState.threads !== "object") {
    askThreadsState.threads = {};
  }
  if (!askThreadsState.threads[key]) {
    askThreadsState.threads[key] = createEmptyThread(key.startsWith("peer:") ? key.slice(5) : null);
  }
  return askThreadsState.threads[key];
}

function getActiveThread() {
  return getOrCreateThread(getActiveThreadKey());
}

function findAskMessageByReqId(reqId) {
  if (!reqId) return null;
  const threads = (askThreadsState && askThreadsState.threads) || {};
  for (const [threadKey, thread] of Object.entries(threads)) {
    if (!thread || !Array.isArray(thread.messages)) continue;
    const idx = thread.messages.findIndex((m) => m && m.id === reqId && m.role === "syke");
    if (idx >= 0) {
      return { threadKey, thread, entry: thread.messages[idx], index: idx };
    }
  }
  return null;
}

function findThreadKeyByContextId(contextId) {
  const needle = String(contextId || "").trim();
  if (!needle) return null;
  const threads = (askThreadsState && askThreadsState.threads) || {};
  for (const [threadKey, thread] of Object.entries(threads)) {
    if (!thread || typeof thread !== "object") continue;
    if (thread.threadId === needle) return threadKey;
    if (Array.isArray(thread.messages) && thread.messages.some((m) => m && m.threadId === needle)) {
      return threadKey;
    }
  }
  return null;
}

function hasWorkingTurnInThread(thread) {
  if (!thread || !Array.isArray(thread.messages)) return null;
  for (let i = thread.messages.length - 1; i >= 0; i -= 1) {
    const m = thread.messages[i];
    if (m && m.role === "syke" && m.threadId === thread.threadId && m.status === "working") {
      return m;
    }
  }
  return null;
}

function threadHasAnyWorkingTurn(threadKey) {
  const thread = askThreadsState.threads && askThreadsState.threads[threadKeyForPeer(threadKey)];
  if (!thread || !Array.isArray(thread.messages)) return false;
  return thread.messages.some((m) => m && m.role === "syke" && m.status === "working");
}

function anyThreadHasWorkingTurn() {
  const threads = (askThreadsState && askThreadsState.threads) || {};
  for (const thr of Object.values(threads)) {
    if (thr && Array.isArray(thr.messages) && thr.messages.some((m) => m && m.role === "syke" && m.status === "working")) {
      return true;
    }
  }
  return false;
}

function formatElapsedSeconds(startedAtMs) {
  const secs = Math.max(0, Math.floor((Date.now() - Number(startedAtMs || Date.now())) / 1000));
  if (secs < 60) return `${secs}s`;
  const mins = Math.floor(secs / 60);
  const rem = secs % 60;
  return `${mins}m ${String(rem).padStart(2, "0")}s`;
}

function updateElapsedLabels() {
  const els = askThread.querySelectorAll("[data-elapsed-started-ms]");
  for (const el of els) {
    const started = Number(el.dataset.elapsedStartedMs || 0);
    if (started) {
      el.textContent = formatElapsedSeconds(started);
    }
  }
}

function syncElapsedTicker() {
  const active = anyThreadHasWorkingTurn();
  if (active && !elapsedTickerId) {
    elapsedTickerId = setInterval(updateElapsedLabels, 1000);
  } else if (!active && elapsedTickerId) {
    clearInterval(elapsedTickerId);
    elapsedTickerId = null;
  }
}

function resolveActiveAskTargetPeer() {
  const peers = getAskablePeers();
  if (!peers.length) return null;
  const activeThread = getActiveThread();
  return selectedPeerKey === "auto"
    ? pickAutoTargetPeer(activeThread)
    : peers.find((p) => p.pubkey === selectedPeerKey) || null;
}

async function requestThreadSyncForPeer(
  peerPubkey,
  { threadId = "", afterSeq = 0, includeLatest = true, force = false } = {}
) {
  const peerLc = String(peerPubkey || "").trim().toLowerCase();
  if (!peerLc || !activeSocket || !pairedDevice || revokedPubkeys.has(peerLc)) return false;
  const nowMs = Date.now();
  const prevMs = Number(lastThreadSyncByPeerMs.get(peerLc) || 0);
  if (!force && nowMs - prevMs < 1500) return false;
  lastThreadSyncByPeerMs.set(peerLc, nowMs);
  try {
    await activeSocket.ensureConnected(3000);
    sendThreadSyncReq(activeSocket, pairedDevice, peerLc, {
      threadId,
      afterSeq,
      limit: 40,
      includeLatest,
    });
    return true;
  } catch {
    return false;
  }
}

async function requestThreadSyncForActiveTarget({ force = false, threadId = "" } = {}) {
  const target = resolveActiveAskTargetPeer();
  if (!target) return false;
  const thread = getActiveThread();
  const targetThreadId = String(threadId || thread.threadId || "").trim();
  let afterSeq = 0;
  if (!threadId && Array.isArray(thread.messages)) {
    for (const m of thread.messages) {
      if (m && m.threadId === targetThreadId && Number(m.remoteSeq || 0) > afterSeq) {
        afterSeq = Number(m.remoteSeq || 0);
      }
    }
  }
  return requestThreadSyncForPeer(target.pubkey, {
    threadId: targetThreadId,
    afterSeq,
    includeLatest: !threadId,
    force,
  });
}

async function selectRemoteThread(remoteThreadId) {
  const cleanId = String(remoteThreadId || "").trim();
  if (!cleanId) return;
  const thread = getActiveThread();
  thread.threadId = cleanId;
  thread.selectedRemoteThreadId = cleanId;
  thread.updatedAt = Math.floor(Date.now() / 1000);
  if (Array.isArray(thread.remoteThreads)) {
    const chosenRemote = thread.remoteThreads.find((rt) => rt && rt.id === cleanId);
    if (chosenRemote && Array.isArray(chosenRemote.proposals) && chosenRemote.proposals.length) {
      thread.proposals = mergeRuntimeProposals(thread.proposals || [], chosenRemote.proposals);
    }
  }
  const hasCachedMsgs = (Array.isArray(thread.messages) ? thread.messages : []).some(
    (m) => m && m.role !== "divider" && m.threadId === cleanId
  );
  clearLoadingRemoteThread();
  if (!hasCachedMsgs) {
    loadingRemoteThreadId = cleanId;
    loadingRemoteThreadTimer = setTimeout(() => {
      if (loadingRemoteThreadId === cleanId) {
        clearLoadingRemoteThread();
        renderAskThread();
      }
    }, 6000);
  }
  await saveAskThreads(askThreadsState);
  renderPeerPicker();
  renderAskThread({ forceScrollBottom: true });
  const sent = await requestThreadSyncForActiveTarget({ force: true, threadId: cleanId });
  if (!sent && loadingRemoteThreadId === cleanId) {
    clearLoadingRemoteThread();
    renderAskThread();
  }
}

function getOrCreateRemoteThreadPillsEl() {
  if (!peerPicker) return null;
  let row = document.getElementById("remoteThreadRow");
  let el = document.getElementById("remoteThreadPills");
  if (!row || !el) {
    row = document.createElement("div");
    row.id = "remoteThreadRow";
    row.className = "thread-switcher";
    row.hidden = true;

    const lbl = document.createElement("span");
    lbl.className = "thread-switcher-label";
    lbl.textContent = "Threads";

    el = document.createElement("div");
    el.id = "remoteThreadPills";
    el.className = "thread-chips";
    el.hidden = true;
    el.setAttribute("aria-label", "Machine threads");

    row.appendChild(lbl);
    row.appendChild(el);
    if (peerHint && peerHint.parentNode === peerPicker) {
      peerPicker.insertBefore(row, peerHint);
    } else {
      peerPicker.appendChild(row);
    }
  }
  return el;
}

function getOrCreateRemoteWorkersEl() {
  if (!peerPicker) return null;
  let el = document.getElementById("remoteWorkersStrip");
  if (!el) {
    el = document.createElement("div");
    el.id = "remoteWorkersStrip";
    el.className = "worker-strip";
    el.hidden = true;
    el.setAttribute("aria-label", "Thread workers");
    peerPicker.appendChild(el);
  }
  return el;
}

function renderRemoteWorkersStrip(activeThread) {
  const strip = getOrCreateRemoteWorkersEl();
  if (!strip) return;
  strip.textContent = "";
  const allWorkers =
    activeThread && Array.isArray(activeThread.remoteWorkers) ? activeThread.remoteWorkers : [];
  const tid = activeThread && activeThread.threadId ? String(activeThread.threadId) : "";
  const matching = allWorkers.filter((w) => w && (!w.thread_id || w.thread_id === tid));
  if (!matching.length) {
    strip.hidden = true;
    return;
  }
  strip.hidden = false;
  for (const w of matching.slice(-4)) {
    const pill = document.createElement("span");
    pill.className = "worker-pill";
    const dot = document.createElement("span");
    const st = String(w.status || "").toLowerCase();
    dot.className =
      st === "running" || st === "working"
        ? "pulse-dot"
        : st === "error" || st === "failed"
          ? "dot dot-err"
          : "dot dot-live";
    const text = document.createElement("span");
    const name = String(w.label || w.target_peer || w.kind || "Worker").trim();
    const shortName = name.length > 22 ? `${name.slice(0, 21)}…` : name;
    const statusWord =
      st === "running" || st === "working"
        ? w.status_message || "running"
        : st === "completed" || st === "done"
          ? "done"
          : st || "done";
    text.textContent = `${shortName} · ${statusWord}`;
    pill.appendChild(dot);
    pill.appendChild(text);
    strip.appendChild(pill);
  }
}

function renderRemoteThreadPills(activeThread) {
  const pillsEl = getOrCreateRemoteThreadPillsEl();
  const rowEl = document.getElementById("remoteThreadRow");
  if (!pillsEl) return;
  pillsEl.textContent = "";
  const list =
    activeThread && Array.isArray(activeThread.remoteThreads) ? activeThread.remoteThreads : [];
  if (!list.length) {
    pillsEl.hidden = true;
    if (rowEl) rowEl.hidden = true;
    return;
  }
  pillsEl.hidden = false;
  if (rowEl) rowEl.hidden = false;
  for (const rt of list.slice(0, 8)) {
    const btn = document.createElement("button");
    btn.type = "button";
    const isSel = rt.id === activeThread.threadId;
    btn.className = isSel ? "thread-chip selected" : "thread-chip";
    btn.dataset.remoteThreadId = rt.id;
    if (rt.active || rt.status === "working") {
      const pDot = document.createElement("span");
      pDot.className = "pulse-dot";
      btn.appendChild(pDot);
    }
    const label = document.createElement("span");
    const rawTitle = String(rt.title || rt.last_preview || "Thread").trim();
    label.textContent = rawTitle.length > 24 ? `${rawTitle.slice(0, 23)}…` : rawTitle;
    btn.appendChild(label);
    if (rt.updated_at) {
      const meta = document.createElement("span");
      meta.className = "peer-pill-meta";
      meta.textContent = formatAge(rt.updated_at);
      btn.appendChild(meta);
    }
    btn.addEventListener("click", () => selectRemoteThread(rt.id));
    pillsEl.appendChild(btn);
  }
}

function selectAskTarget(nextKey) {
  clearLoadingRemoteThread();
  selectedPeerKey = nextKey || "auto";
  askThreadsState.activeKey = getActiveThreadKey();
  saveAskThreads(askThreadsState).catch(() => {});
  renderPeerPicker();
  renderAskThread({ forceScrollBottom: true });
  requestThreadSyncForActiveTarget({ force: true });
}

function renderPeerPicker() {
  const peers = getAskablePeers();
  updateLiveDotIndicator();
  updatePairedFootMeta();
  peerPills.textContent = "";

  if (selectedPeerKey !== "auto" && !peers.some((p) => p.pubkey === selectedPeerKey)) {
    selectedPeerKey = "auto";
    askThreadsState.activeKey = "auto";
  }

  // Hide multi-machine switcher completely when 0 or 1 machine is paired (zero clutter!)
  const showSwitcher = peers.length > 1;
  peerPills.hidden = !showSwitcher;
  peerPills.setAttribute("aria-hidden", String(!showSwitcher));
  if (pingPeersBtn) {
    pingPeersBtn.title = showSwitcher
      ? "Check which paired machines are awake"
      : "Check if your paired machine is awake";
  }

  if (showSwitcher) {
    // Auto pill
    const autoBtn = document.createElement("button");
    autoBtn.type = "button";
    autoBtn.className = selectedPeerKey === "auto" ? "peer-pill selected" : "peer-pill";
    if (threadHasAnyWorkingTurn("auto")) {
      const pDot = document.createElement("span");
      pDot.className = "pulse-dot";
      autoBtn.appendChild(pDot);
    }
    const autoLabel = document.createElement("span");
    autoLabel.textContent = "Auto";
    autoBtn.appendChild(autoLabel);
    autoBtn.addEventListener("click", () => selectAskTarget("auto"));
    peerPills.appendChild(autoBtn);

    const pageAuthor = String((activeCard && activeCard.source_machine) || "").toLowerCase();
    for (const peer of peers) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = selectedPeerKey === peer.pubkey ? "peer-pill selected" : "peer-pill";
      const dot = document.createElement("span");
      const live = isPeerAwake(peer.pubkey);
      const working = threadHasAnyWorkingTurn(threadKeyForPeer(peer.pubkey));
      dot.className = working ? "pulse-dot" : live ? "dot dot-live" : "dot";

      const nameSpan = document.createElement("span");
      nameSpan.textContent = peer.name;

      const metaSpan = document.createElement("span");
      metaSpan.className = "peer-pill-meta";
      const isAuthor =
        pageAuthor &&
        (peer.name.toLowerCase() === pageAuthor || pageAuthor.includes(peer.name.toLowerCase()));
      if (live) {
        const rtt = peerLiveRttMs.get(peer.pubkey)?.rttMs;
        metaSpan.textContent = isAuthor ? `${rtt}ms · author` : `${rtt}ms`;
      } else if (peer.last_seen_at) {
        metaSpan.textContent = formatAge(peer.last_seen_at);
      } else {
        metaSpan.textContent = "asleep";
      }

      btn.appendChild(dot);
      btn.appendChild(nameSpan);
      btn.appendChild(metaSpan);
      btn.addEventListener("click", () => selectAskTarget(peer.pubkey));
      peerPills.appendChild(btn);
    }
  }

  // Calm status hint underneath pills
  const activeThread = getActiveThread();
  renderRemoteThreadPills(activeThread);
  renderRemoteWorkersStrip(activeThread);
  const target =
    selectedPeerKey === "auto"
      ? pickAutoTargetPeer(activeThread)
      : peers.find((p) => p.pubkey === selectedPeerKey) || null;
  if (!target) {
    peerHint.textContent = "No paired machines found yet. Pair a machine to ask Syke remotely.";
  } else if (isPeerAwake(target.pubkey)) {
    const projs =
      target.active_projects && target.active_projects.length
        ? ` · Knows: ${target.active_projects.slice(0, 4).join(", ")}`
        : "";
    const stickyNote =
      selectedPeerKey === "auto" &&
      showSwitcher &&
      activeThread.stickyPeerPubkey === target.pubkey
        ? `Thread on ${target.name} (awake)`
        : `Sending to ${target.name} (awake)`;
    peerHint.textContent = `${stickyNote}${projs}`;
  } else {
    peerHint.textContent = `${target.name} appears asleep right now. You can still ask — it will answer when it wakes.`;
  }
}

async function probeAllPeers() {
  if (!activeSocket || !pairedDevice) return;
  const peers = getAskablePeers();
  if (!peers.length) return;
  try {
    await activeSocket.ensureConnected();
  } catch {
    peerHint.textContent = "Relay offline right now. Your open page stays readable until you reconnect.";
    return;
  }
  const nowMs = Date.now();
  for (const peer of peers) {
    const pingId = `ping-${peer.pubkey.slice(0, 8)}-${nowMs}`;
    activePingBatch.set(pingId, { sentAtMs: nowMs, targetPk: peer.pubkey });
    try {
      sendPeerPing(activeSocket, pairedDevice, peer.pubkey, pingId);
    } catch {}
  }
  setTimeout(() => {
    renderPeerPicker();
  }, 2100);
}

pingPeersBtn.addEventListener("click", async () => {
  const count = getAskablePeers().length;
  peerHint.textContent = count > 1 ? "Checking paired machines…" : "Checking paired machine…";
  if (reconnectPairedFn) {
    try {
      await reconnectPairedFn({ forceReconnect: true });
      return;
    } catch {}
  }
  probeAllPeers();
});

// --- Ask Syke Conversation Threads (Per-Machine, Queued Follow-Ups, Stop, Page Cards) ---

function renderAskContextChip() {
  if (!activeCard) {
    contextChipRow.hidden = true;
    return;
  }
  contextChipRow.hidden = false;
  const title = activeCard.title || "Untitled";
  contextChipLabel.textContent = attachPageContext
    ? `Page attached: "${title}"`
    : `Open page: "${title}"`;
  contextToggleBtn.textContent = attachPageContext ? "Attached ✓" : "+ Attach";
  contextToggleBtn.classList.toggle("btn-active", attachPageContext);
}

contextToggleBtn.addEventListener("click", () => {
  attachPageContext = !attachPageContext;
  renderAskContextChip();
});

function buildSavedPageCardsEl(text) {
  const pageIds = extractPageRefsFromText(text).slice(0, MAX_PAGE_CARDS_PER_MSG);
  if (!pageIds.length) return null;

  const listEl = document.createElement("div");
  listEl.className = "msg-page-cards";

  for (const pid of pageIds) {
    const matched = findCardByPageId(pid);
    const shortId = pid.slice(0, 12);
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "msg-page-card";
    btn.setAttribute("data-page-id", shortId);

    const main = document.createElement("div");
    main.className = "msg-page-card-main";

    const kicker = document.createElement("span");
    kicker.className = "msg-page-card-kicker";
    const dot = document.createElement("span");
    dot.className = matched ? "dot dot-live" : "dot";
    const kickerText = document.createElement("span");
    kickerText.textContent = matched && matched.source_machine
      ? `Saved page · ${matched.source_machine}`
      : "Saved page";
    kicker.appendChild(dot);
    kicker.appendChild(kickerText);

    const titleEl = document.createElement("span");
    titleEl.className = "msg-page-card-title";
    titleEl.textContent =
      matched && matched.title ? String(matched.title) : `Open saved page · ${shortId}`;

    const subEl = document.createElement("span");
    subEl.className = "msg-page-card-sub";
    if (matched) {
      const age = formatAge(matched._ts);
      subEl.textContent = [age, `#page=${shortId}`].filter(Boolean).join(" · ");
    } else {
      subEl.textContent = `#page=${shortId} · Tap to open in viewer`;
    }

    main.appendChild(kicker);
    main.appendChild(titleEl);
    main.appendChild(subEl);

    const arrow = document.createElement("span");
    arrow.className = "msg-page-card-arrow";
    arrow.textContent = "Open →";

    btn.appendChild(main);
    btn.appendChild(arrow);
    btn.addEventListener("click", () => openPageByIdFromChat(pid));
    listEl.appendChild(btn);
  }

  return listEl;
}

// --- Runtime Proposal Approval Cards (Zero innerHTML, Strict URL Check, Zero Secret Storage) ---

function clearPendingProposalAction(proposalId) {
  const rec = pendingProposalActions.get(proposalId);
  if (rec && rec.timerId) {
    clearTimeout(rec.timerId);
  }
  pendingProposalActions.delete(proposalId);
}

function setPendingProposalAction(proposalId, label, decision = "") {
  clearPendingProposalAction(proposalId);
  const timerId = setTimeout(() => {
    if (pendingProposalActions.has(proposalId)) {
      pendingProposalActions.delete(proposalId);
      proposalErrors.set(
        proposalId,
        "No response from your paired machine yet. It may be asleep — you can retry once awake."
      );
      renderAskThreadSafe();
    }
  }, 20_000);
  pendingProposalActions.set(proposalId, { label, decision, timerId });
}

function effectiveProposalStatus(proposal) {
  const raw = String((proposal && proposal.status) || "pending").trim().toLowerCase();
  const expiresAt = Number(proposal && proposal.expires_at);
  if (
    raw === "pending" &&
    Number.isFinite(expiresAt) &&
    expiresAt > 0 &&
    Date.now() / 1000 > expiresAt
  ) {
    return "expired";
  }
  return raw;
}

function oauthUrlHasLocalhostRedirect(safeHref) {
  if (!safeHref || typeof URL !== "function") return false;
  try {
    const parsed = new URL(safeHref);
    for (const [k, v] of parsed.searchParams.entries()) {
      const keyLc = String(k || "").toLowerCase();
      if (
        keyLc === "redirect_uri" ||
        keyLc === "redirect_url" ||
        keyLc === "callback" ||
        keyLc === "callback_url" ||
        keyLc === "return_to"
      ) {
        const val = String(v || "").trim();
        if (!val) continue;
        try {
          const inner = new URL(val);
          const host = String(inner.hostname || "").toLowerCase();
          if (host === "localhost" || host === "127.0.0.1" || host === "[::1]" || host === "::1") {
            return true;
          }
        } catch {
          if (/^https?:\/\/(localhost|127\.0\.0\.1|\[::1\])(?::\d+)?(\/|$|\?)/i.test(val)) {
            return true;
          }
        }
      }
    }
  } catch {}
  return false;
}

function getActiveProposalInput() {
  const activeProposalInput =
    typeof document !== "undefined" &&
    document.activeElement &&
    document.activeElement.closest &&
    document.activeElement.closest(".proposal-card")
      ? document.activeElement
      : null;
  if (!activeProposalInput || !askThread) return null;
  const tag = String(activeProposalInput.tagName || "").toUpperCase();
  if (tag !== "INPUT" && tag !== "TEXTAREA") return null;
  const card = activeProposalInput.closest(".proposal-card");
  if (!card) return null;
  if (typeof askThread.contains === "function" && !askThread.contains(card)) return null;
  return activeProposalInput;
}

function syncActiveThreadProposalsInPlace() {
  const threadKey = getActiveThreadKey();
  const thread = getOrCreateThread(threadKey);
  const threadProposals = mergeRuntimeProposals(
    [],
    (Array.isArray(thread.proposals) ? thread.proposals : []).filter(
      (p) => p && (!p.thread_id || p.thread_id === thread.threadId)
    )
  );
  for (const prop of threadProposals) {
    updateProposalCardInPlace(prop, threadKey, thread);
  }
}

function renderAskThreadSafe({ forceScrollBottom = false } = {}) {
  if (getActiveProposalInput()) {
    deferredAskThreadRender = true;
    syncActiveThreadProposalsInPlace();
    return false;
  }
  deferredAskThreadRender = false;
  renderAskThread({ forceScrollBottom });
  return true;
}

function proposalActionBadgeLabel(action) {
  switch (String(action || "").trim()) {
    case "switch_model":
      return "Model Switch";
    case "configure_provider":
      return "Provider / Cluster";
    case "start_oauth":
      return "OAuth Sign-In";
    case "upgrade_pi":
      return "Pi Upgrade";
    case "update_config":
      return "Config Update";
    default:
      return "Runtime Action";
  }
}

function proposalStatusInfo(status) {
  switch (String(status || "pending").trim().toLowerCase()) {
    case "applying":
      return { label: "Applying & testing…", pillCls: "status-applying", cardCls: "is-applying" };
    case "awaiting_oauth":
      return {
        label: "Sign in required",
        pillCls: "status-awaiting-oauth",
        cardCls: "is-awaiting-oauth",
      };
    case "applied":
      return { label: "Applied ✓", pillCls: "status-applied", cardCls: "is-applied" };
    case "failed":
      return { label: "Failed", pillCls: "status-failed", cardCls: "is-failed" };
    case "rejected":
      return { label: "Canceled", pillCls: "status-rejected", cardCls: "is-rejected" };
    case "expired":
      return { label: "Expired", pillCls: "status-expired", cardCls: "is-expired" };
    default:
      return { label: "Pending approval", pillCls: "status-pending", cardCls: "is-pending" };
  }
}

function formatProposalMetaLine(proposal) {
  const p = proposal && proposal.params && typeof proposal.params === "object" ? proposal.params : {};
  const parts = [];
  if (p.provider && p.model) parts.push(`${p.provider} / ${p.model}`);
  else if (p.provider) parts.push(p.provider);
  else if (p.model) parts.push(p.model);
  if (p.thinking_level) parts.push(`thinking: ${p.thinking_level}`);
  if (p.base_url) parts.push(p.base_url);
  if (p.api) parts.push(`api: ${p.api}`);
  if (p.target_version) parts.push(`target: ${p.target_version}`);
  if (p.config_key && p.config_value) {
    parts.push(
      p.previous_value
        ? `${p.config_key}: ${p.previous_value} → ${p.config_value}`
        : `${p.config_key} = ${p.config_value}`
    );
  }
  return parts.join(" · ");
}

function resolveProposalTargetPeer(proposal, threadKey, thread) {
  const peers = getAskablePeers();
  const explicitPk = String((proposal && proposal.peer_pubkey) || "").trim().toLowerCase();
  if (explicitPk) {
    const matchedByPk = peers.find((p) => p.pubkey === explicitPk);
    if (matchedByPk) return matchedByPk;
  }
  const origin = String((proposal && proposal.origin_machine) || "").trim().toLowerCase();
  if (origin) {
    const matchedByOrigin = peers.find(
      (p) => String(p.name || "").trim().toLowerCase() === origin
    );
    if (matchedByOrigin) return matchedByOrigin;
  }
  if (threadKey && threadKey.startsWith("peer:")) {
    const pk = threadKey.slice(5).trim().toLowerCase();
    const matched = peers.find((p) => p.pubkey === pk);
    if (matched) return matched;
  }
  if (thread && thread.stickyPeerPubkey) {
    const matched = peers.find((p) => p.pubkey === thread.stickyPeerPubkey);
    if (matched) return matched;
  }
  const active = resolveActiveAskTargetPeer();
  if (active) return active;
  return peers.find((p) => peerSupportsRuntimeControl(p.pubkey)) || peers[0] || null;
}

async function dispatchProposalControlAction(
  proposal,
  threadKey,
  thread,
  { decision, apiKey = "", oauthCode = "", pendingLabel = "Sending…" }
) {
  if (!proposal || !proposal.id) return;
  if (!activeSocket || !pairedDevice) {
    proposalErrors.set(proposal.id, "Not connected to relay right now.");
    renderAskThread();
    return;
  }
  const target = resolveProposalTargetPeer(proposal, threadKey, thread);
  if (!target || !target.pubkey) {
    proposalErrors.set(proposal.id, "No paired machine available for this action.");
    renderAskThread();
    return;
  }
  proposalErrors.delete(proposal.id);
  setPendingProposalAction(proposal.id, pendingLabel, decision);
  if (!updateProposalCardInPlace(proposal, threadKey, thread)) {
    renderAskThread();
  }
  try {
    await activeSocket.ensureConnected(3000);
    sendControlAction(activeSocket, pairedDevice, target.pubkey, {
      proposalId: proposal.id,
      decision,
      apiKey,
      oauthCode,
    });
  } catch (err) {
    clearPendingProposalAction(proposal.id);
    proposalErrors.set(
      proposal.id,
      String((err && err.message) || "Could not send action — check relay connection.")
    );
    if (!updateProposalCardInPlace(proposal, threadKey, thread)) {
      renderAskThread();
    }
  }
}

function buildProposalCardEl(proposal, threadKey, thread) {
  const effectiveStatus = effectiveProposalStatus(proposal);
  const stInfo = proposalStatusInfo(effectiveStatus);
  const rawPendingState = pendingProposalActions.get(proposal.id) || null;
  const pendingState = effectiveStatus === "expired" ? null : rawPendingState;
  const errMsg = proposalErrors.get(proposal.id) || "";

  const card = document.createElement("div");
  card.className = `proposal-card ${stInfo.cardCls}`;
  card.dataset.proposalId = proposal.id;
  card.dataset.proposalStatus = effectiveStatus;

  // Header
  const head = document.createElement("div");
  head.className = "proposal-card-head";

  const headLeft = document.createElement("div");
  headLeft.className = "proposal-head-left";

  const badge = document.createElement("span");
  badge.className = "proposal-badge";
  badge.textContent = proposalActionBadgeLabel(proposal.action);
  headLeft.appendChild(badge);

  if (proposal.origin_machine) {
    const machineEl = document.createElement("span");
    machineEl.className = "proposal-machine";
    machineEl.textContent = proposal.origin_machine;
    headLeft.appendChild(machineEl);
  }

  const statusPill = document.createElement("span");
  statusPill.className = `proposal-status ${stInfo.pillCls}`;
  if (effectiveStatus === "applying" || pendingState) {
    const pDot = document.createElement("span");
    pDot.className = "pulse-dot";
    statusPill.appendChild(pDot);
  }
  const statusText = document.createElement("span");
  statusText.textContent = pendingState ? pendingState.label : stInfo.label;
  statusPill.appendChild(statusText);

  head.appendChild(headLeft);
  head.appendChild(statusPill);
  card.appendChild(head);

  // Title
  const titleEl = document.createElement("div");
  titleEl.className = "proposal-title";
  titleEl.textContent = proposal.title || proposalActionBadgeLabel(proposal.action);
  card.appendChild(titleEl);

  // Target detail line (non-secret params only)
  const metaStr = formatProposalMetaLine(proposal);
  if (metaStr) {
    const metaEl = document.createElement("div");
    metaEl.className = "proposal-meta";
    metaEl.textContent = metaStr;
    card.appendChild(metaEl);
  }

  const localErrEl = document.createElement("div");
  localErrEl.className = "proposal-error";
  localErrEl.textContent = errMsg;
  localErrEl.hidden = !errMsg;

  const setLocalErr = (msg) => {
    const clean = String(msg || "").trim();
    if (clean) proposalErrors.set(proposal.id, clean);
    else proposalErrors.delete(proposal.id);
    localErrEl.textContent = clean;
    localErrEl.hidden = !clean;
  };

  if (effectiveStatus === "pending") {
    let keyInput = null;
    if (proposal.needs_api_key) {
      const inputRow = document.createElement("div");
      inputRow.className = "proposal-input-row";
      keyInput = document.createElement("input");
      keyInput.type = "password";
      keyInput.className = "proposal-input";
      keyInput.autocomplete = "off";
      keyInput.spellcheck = false;
      keyInput.placeholder = "API key (sent directly to host, never to chat)";
      keyInput.setAttribute("aria-label", "API key");
      keyInput.disabled = Boolean(pendingState);
      inputRow.appendChild(keyInput);
      card.appendChild(inputRow);
    }

    const actions = document.createElement("div");
    actions.className = "proposal-actions";

    const approveBtn = document.createElement("button");
    approveBtn.type = "button";
    approveBtn.className = "btn btn-accent proposal-btn";
    approveBtn.textContent = pendingState ? pendingState.label : "Approve";
    approveBtn.disabled = Boolean(pendingState);

    const cancelBtn = document.createElement("button");
    cancelBtn.type = "button";
    cancelBtn.className = "btn btn-ghost proposal-btn";
    cancelBtn.textContent = "Cancel";
    cancelBtn.disabled = Boolean(pendingState);

    const handleApprove = () => {
      if (approveBtn.disabled || pendingProposalActions.has(proposal.id)) return;
      let apiKey = "";
      if (keyInput) {
        apiKey = String(keyInput.value || "").trim();
        if (!apiKey) {
          setLocalErr("Enter an API key to continue.");
          keyInput.focus();
          return;
        }
        // Clear secret immediately before dispatch; never persisted anywhere
        keyInput.value = "";
      }
      approveBtn.disabled = true;
      cancelBtn.disabled = true;
      dispatchProposalControlAction(proposal, threadKey, thread, {
        decision: "approve",
        apiKey,
        pendingLabel: "Sending approval…",
      });
    };

    const handleCancel = () => {
      if (cancelBtn.disabled || pendingProposalActions.has(proposal.id)) return;
      if (keyInput) keyInput.value = "";
      approveBtn.disabled = true;
      cancelBtn.disabled = true;
      dispatchProposalControlAction(proposal, threadKey, thread, {
        decision: "reject",
        pendingLabel: "Canceling…",
      });
    };

    approveBtn.addEventListener("click", handleApprove);
    cancelBtn.addEventListener("click", handleCancel);
    if (keyInput) {
      keyInput.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter") {
          ev.preventDefault();
          handleApprove();
        }
      });
    }

    actions.appendChild(approveBtn);
    actions.appendChild(cancelBtn);
    card.appendChild(actions);
    card.appendChild(localErrEl);
    return card;
  }

  if (effectiveStatus === "awaiting_oauth") {
    if (proposal.oauth_instructions) {
      const hintEl = document.createElement("div");
      hintEl.className = "proposal-hint";
      hintEl.textContent = proposal.oauth_instructions;
      card.appendChild(hintEl);
    }

    if (proposal.oauth_code) {
      const codeRow = document.createElement("div");
      codeRow.className = "proposal-oauth-code-row";
      const codeEl = document.createElement("code");
      codeEl.className = "proposal-oauth-code";
      codeEl.textContent = proposal.oauth_code;
      const copyBtn = document.createElement("button");
      copyBtn.type = "button";
      copyBtn.className = "btn proposal-btn";
      copyBtn.textContent = "Copy code";
      copyBtn.addEventListener("click", () =>
        copyTextWithFeedback(proposal.oauth_code, copyBtn, "Copy code", "Copied")
      );
      codeRow.appendChild(codeEl);
      codeRow.appendChild(copyBtn);
      card.appendChild(codeRow);
    }

    const actions = document.createElement("div");
    actions.className = "proposal-actions";

    const safeOauthUrl = parseSafeHttpHref(proposal.oauth_url);
    if (safeOauthUrl) {
      const loginLink = document.createElement("a");
      loginLink.className = "btn btn-accent proposal-btn";
      loginLink.href = safeOauthUrl;
      loginLink.target = "_blank";
      loginLink.rel = "noopener noreferrer";
      loginLink.textContent = "Open login page ↗";
      actions.appendChild(loginLink);

      const copyLinkBtn = document.createElement("button");
      copyLinkBtn.type = "button";
      copyLinkBtn.className = "btn proposal-btn proposal-btn-copy-link";
      copyLinkBtn.textContent = "Copy link";
      copyLinkBtn.addEventListener("click", () =>
        copyTextWithFeedback(safeOauthUrl, copyLinkBtn, "Copy link", "Copied ✓")
      );
      actions.appendChild(copyLinkBtn);
    }

    const cancelBtn = document.createElement("button");
    cancelBtn.type = "button";
    cancelBtn.className = "btn btn-ghost proposal-btn";
    cancelBtn.textContent = "Cancel";
    cancelBtn.disabled = Boolean(pendingState);
    cancelBtn.addEventListener("click", () => {
      if (cancelBtn.disabled || pendingProposalActions.has(proposal.id)) return;
      cancelBtn.disabled = true;
      dispatchProposalControlAction(proposal, threadKey, thread, {
        decision: "reject",
        pendingLabel: "Canceling…",
      });
    });
    actions.appendChild(cancelBtn);
    card.appendChild(actions);

    if (safeOauthUrl && oauthUrlHasLocalhostRedirect(safeOauthUrl)) {
      const localhostHint = document.createElement("div");
      localhostHint.className = "proposal-hint proposal-oauth-localhost-hint";
      localhostHint.textContent =
        "If your browser says it can't connect to localhost after signing in, copy the full URL from the address bar and paste it below.";
      card.appendChild(localhostHint);
    }

    if (proposal.oauth_needs_input) {
      const inputRow = document.createElement("div");
      inputRow.className = "proposal-input-row";

      const codeInput = document.createElement("input");
      codeInput.type = "text";
      codeInput.className = "proposal-input";
      codeInput.autocomplete = "off";
      codeInput.spellcheck = false;
      codeInput.placeholder = proposal.oauth_input_prompt || "Paste code or callback URL";
      codeInput.setAttribute("aria-label", codeInput.placeholder);
      codeInput.disabled = Boolean(pendingState);

      const submitBtn = document.createElement("button");
      submitBtn.type = "button";
      submitBtn.className = "btn btn-accent proposal-btn";
      submitBtn.textContent = pendingState ? pendingState.label : "Submit";
      submitBtn.disabled = Boolean(pendingState);

      const handleSubmitCode = () => {
        if (submitBtn.disabled || pendingProposalActions.has(proposal.id)) return;
        const val = String(codeInput.value || "").trim();
        if (!val) {
          setLocalErr("Paste the sign-in code or callback URL first.");
          codeInput.focus();
          return;
        }
        codeInput.value = "";
        submitBtn.disabled = true;
        dispatchProposalControlAction(proposal, threadKey, thread, {
          decision: "oauth_input",
          oauthCode: val,
          pendingLabel: "Submitting…",
        });
      };

      submitBtn.addEventListener("click", handleSubmitCode);
      codeInput.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter") {
          ev.preventDefault();
          handleSubmitCode();
        }
      });

      inputRow.appendChild(codeInput);
      inputRow.appendChild(submitBtn);
      card.appendChild(inputRow);
    }

    if (proposal.result_message) {
      const progress = document.createElement("div");
      progress.className = "proposal-progress";
      if (!proposal.oauth_needs_input) {
        const pDot = document.createElement("span");
        pDot.className = "pulse-dot";
        progress.appendChild(pDot);
      }
      const pText = document.createElement("span");
      pText.textContent = proposal.result_message;
      progress.appendChild(pText);
      card.appendChild(progress);
    }

    card.appendChild(localErrEl);
    return card;
  }

  if (effectiveStatus === "applying") {
    const progress = document.createElement("div");
    progress.className = "proposal-progress";
    const pDot = document.createElement("span");
    pDot.className = "pulse-dot";
    const pText = document.createElement("span");
    pText.textContent = proposal.result_message || "Testing & applying…";
    progress.appendChild(pDot);
    progress.appendChild(pText);
    card.appendChild(progress);
    return card;
  }

  // Final state: applied | failed | rejected | expired
  const resultEl = document.createElement("div");
  resultEl.className =
    effectiveStatus === "failed"
      ? "proposal-result is-error"
      : effectiveStatus === "applied"
        ? "proposal-result is-ok"
        : "proposal-result";
  const fallbackText =
    effectiveStatus === "applied"
      ? "Applied."
      : effectiveStatus === "rejected"
        ? "Canceled."
        : effectiveStatus === "expired"
          ? "Expired — ask Syke to propose again"
          : "Action failed.";
  resultEl.textContent = proposal.result_message || fallbackText;
  card.appendChild(resultEl);
  return card;
}

function updateProposalCardInPlace(proposal, threadKey = getActiveThreadKey(), thread = getActiveThread()) {
  if (!proposal || !proposal.id || !askThread) return false;
  if (proposal.thread_id && thread && thread.threadId && proposal.thread_id !== thread.threadId) {
    return false;
  }
  const effectiveStatus = effectiveProposalStatus(proposal);
  const safeId =
    typeof CSS !== "undefined" && typeof CSS.escape === "function"
      ? CSS.escape(String(proposal.id))
      : String(proposal.id).replace(/["\\]/g, "\\$&");
  const existing = askThread.querySelector(`.proposal-card[data-proposal-id="${safeId}"]`);
  const wasNearBottom =
    askThread.scrollHeight - askThread.scrollTop - askThread.clientHeight < 96;

  if (existing) {
    const activeEl = document.activeElement;
    const isEditing =
      activeEl &&
      existing.contains(activeEl) &&
      String(activeEl.tagName || "").toUpperCase() === "INPUT" &&
      existing.dataset.proposalStatus === effectiveStatus &&
      !pendingProposalActions.has(proposal.id);
    if (isEditing) {
      return true;
    }
    const nextCard = buildProposalCardEl(proposal, threadKey, thread);
    existing.replaceWith(nextCard);
    return true;
  }

  const emptyEl = askThread.querySelector(".ask-empty");
  if (emptyEl) emptyEl.remove();
  askThread.appendChild(buildProposalCardEl(proposal, threadKey, thread));
  if (wasNearBottom) {
    askThread.scrollTop = askThread.scrollHeight;
  }
  return true;
}

function updateAskBubbleInPlace(entry) {
  if (!entry || !entry.id || !askThread) return false;
  const safeId =
    typeof CSS !== "undefined" && typeof CSS.escape === "function"
      ? CSS.escape(String(entry.id))
      : String(entry.id).replace(/["\\]/g, "\\$&");
  const card = askThread.querySelector(`.msg-syke[data-msg-id="${safeId}"]`);
  if (!card) return false;

  const wasNearBottom =
    askThread.scrollHeight - askThread.scrollTop - askThread.clientHeight < 96;

  let statusEl = card.querySelector(".msg-status");
  if (!statusEl) {
    statusEl = document.createElement("div");
    statusEl.className = "msg-status";
    card.appendChild(statusEl);
  }
  statusEl.textContent = entry.statusText || "Thinking…";

  let partialEl = card.querySelector(".msg-partial");
  if (entry.partialText) {
    if (!partialEl) {
      partialEl = document.createElement("div");
      partialEl.className = "msg-body msg-partial";
      card.appendChild(partialEl);
    }
    renderSafeMarkdown(partialEl, entry.partialText);
  } else if (partialEl) {
    partialEl.remove();
  }

  if (wasNearBottom) {
    askThread.scrollTop = askThread.scrollHeight;
  }
  return true;
}

function renderAskThread({ forceScrollBottom = false } = {}) {
  deferredAskThreadRender = false;
  const threadKey = getActiveThreadKey();
  const thread = getOrCreateThread(threadKey);
  const allMessages = Array.isArray(thread.messages) ? thread.messages : [];
  const messages =
    thread.selectedRemoteThreadId && thread.selectedRemoteThreadId === thread.threadId
      ? allMessages.filter((m) => m && m.role !== "divider" && m.threadId === thread.threadId)
      : allMessages;
  const activeWorking = hasWorkingTurnInThread(thread);
  const workingCanSteer = Boolean(
    activeWorking && peerSupportsSteer(activeWorking.targetPubkey || thread.stickyPeerPubkey)
  );

  // Never lock out the composer while a turn is working: offer crisp live Steer on v2 peers
  // or clean automatic follow-up queuing on legacy peers!
  if (askSendBtn) {
    askSendBtn.disabled = false;
    askSendBtn.textContent = activeWorking ? (workingCanSteer ? "Steer" : "Queue") : "Send";
    askSendBtn.title = activeWorking
      ? workingCanSteer
        ? "Steer this live turn without stopping it"
        : "Queue message to send as soon as this turn finishes"
      : "Send message";
  }
  if (askInput) {
    askInput.disabled = false;
    askInput.placeholder = activeWorking
      ? workingCanSteer
        ? "Steer Syke mid-flight…"
        : "Queue next message…"
      : "Ask your awake Syke…";
  }

  const wasNearBottom =
    forceScrollBottom ||
    askThread.scrollHeight - askThread.scrollTop - askThread.clientHeight < 96;

  const threadProposals = mergeRuntimeProposals(
    [],
    (Array.isArray(thread.proposals) ? thread.proposals : []).filter(
      (p) => p && (!p.thread_id || p.thread_id === thread.threadId)
    )
  );

  askThread.textContent = "";
  if (!messages.length && !threadProposals.length) {
    const empty = document.createElement("div");
    empty.className = "ask-empty";
    if (loadingRemoteThreadId && loadingRemoteThreadId === thread.threadId) {
      const loadHead = document.createElement("div");
      loadHead.className = "ask-loading-head";
      const pDot = document.createElement("span");
      pDot.className = "pulse-dot";
      const strong = document.createElement("strong");
      strong.textContent = "Loading thread…";
      loadHead.appendChild(pDot);
      loadHead.appendChild(strong);
      const p = document.createElement("p");
      p.textContent = "Syncing messages from your paired machine.";
      empty.appendChild(loadHead);
      empty.appendChild(p);
    } else {
      const strong = document.createElement("strong");
      strong.textContent = "Talk to your awake Syke.";
      const p = document.createElement("p");
      p.textContent =
        "Questions are encrypted end-to-end and answered by your paired machine's full-quality Syke — never degraded.";
      empty.appendChild(strong);
      empty.appendChild(p);
    }
    askThread.appendChild(empty);
    return;
  }

  for (const item of messages) {
    if (!item || typeof item !== "object") continue;

    if (item.role === "divider") {
      const divEl = document.createElement("div");
      divEl.className = "msg-divider";
      divEl.textContent = `New thread · ${formatClock(item.ts)}`;
      askThread.appendChild(divEl);
      continue;
    }

    const wrap = document.createElement("div");
    wrap.className = "msg";
    if (item.id) {
      wrap.dataset.msgId = String(item.id);
    }

    if (item.role === "user") {
      const bubble = document.createElement("div");
      bubble.className = "msg-user";
      bubble.textContent = item.text;
      wrap.appendChild(bubble);

      const itemIsSteered = Boolean(
        item.steered || (item.meta && (item.meta.steered || item.meta.steer))
      );
      if (itemIsSteered) {
        const steerChip = document.createElement("div");
        steerChip.className = "msg-queued-chip";
        const sDot = document.createElement("span");
        sDot.className = item.steerAcked === false ? "dot dot-warn" : "dot dot-live";
        const sLabel = document.createElement("span");
        sLabel.textContent = item.steerAcked === false ? "Steering…" : "Steered";
        steerChip.appendChild(sDot);
        steerChip.appendChild(sLabel);
        wrap.appendChild(steerChip);
      } else if (item.queuedSend) {
        const chip = document.createElement("div");
        chip.className = "msg-queued-chip";
        const qDot = document.createElement("span");
        qDot.className = "dot dot-warn";
        const qLabel = document.createElement("span");
        qLabel.textContent = activeWorking ? "Queued — sending next…" : "Queued — sends next";
        chip.appendChild(qDot);
        chip.appendChild(qLabel);

        if (!activeWorking) {
          const sendNowBtn = document.createElement("button");
          sendNowBtn.type = "button";
          sendNowBtn.className = "msg-queued-action";
          sendNowBtn.textContent = "Send now";
          sendNowBtn.addEventListener("click", () => {
            sendRemoteAsk({
              overrideText: item.text,
              overrideTargetPubkey: item.queuedTargetPubkey || null,
              overrideThreadKey: threadKey,
              existingUserMsgId: item.id,
              overridePageContext: item.queuedPageContext || null,
            });
          });
          chip.appendChild(sendNowBtn);
        }

        const rmBtn = document.createElement("button");
        rmBtn.type = "button";
        rmBtn.className = "msg-queued-action";
        rmBtn.setAttribute("aria-label", "Remove queued follow-up");
        rmBtn.textContent = "×";
        rmBtn.addEventListener("click", async () => {
          const idx = thread.messages.findIndex((m) => m && m.id === item.id);
          if (idx >= 0) {
            thread.messages.splice(idx, 1);
            await saveAskThreads(askThreadsState);
            renderAskThread();
          }
        });
        chip.appendChild(rmBtn);
        wrap.appendChild(chip);
      }
    } else {
      const card = document.createElement("div");
      card.className = "msg-syke";
      if (item.id) {
        card.dataset.msgId = String(item.id);
      }

      const head = document.createElement("div");
      head.className = "msg-syke-head";

      const author = document.createElement("span");
      author.className = "msg-syke-author";
      const dot = document.createElement("span");
      dot.className =
        item.status === "error"
          ? "dot dot-err"
          : item.status === "queued"
            ? "dot dot-warn"
            : item.status === "working"
              ? "pulse-dot"
              : item.status === "cancelled"
                ? "dot"
                : "dot dot-live";
      const authorLabel = document.createElement("span");
      authorLabel.textContent = `Syke · ${item.machine || "Machine"} · ${formatClock(item.ts)}`;
      author.appendChild(dot);
      author.appendChild(authorLabel);
      head.appendChild(author);

      const actions = document.createElement("span");
      actions.className = "msg-syke-actions";

      if (item.status === "working") {
        const elapsed = document.createElement("span");
        elapsed.className = "msg-elapsed";
        const startedMs = Number(item.startedAtMs || (item.ts ? item.ts * 1000 : Date.now()));
        elapsed.dataset.elapsedStartedMs = String(startedMs);
        elapsed.textContent = formatElapsedSeconds(startedMs);
        actions.appendChild(elapsed);

        const stopBtn = document.createElement("button");
        stopBtn.type = "button";
        stopBtn.className = "btn btn-stop";
        stopBtn.textContent = "Stop";
        stopBtn.addEventListener("click", () => cancelRemoteAsk(item.id));
        actions.appendChild(stopBtn);
      } else if (item.status === "queued") {
        const stopBtn = document.createElement("button");
        stopBtn.type = "button";
        stopBtn.className = "btn btn-stop";
        stopBtn.textContent = "Cancel";
        stopBtn.addEventListener("click", () => cancelRemoteAsk(item.id));
        actions.appendChild(stopBtn);
      } else if (item.status === "done" && item.text) {
        const shareBtn = document.createElement("button");
        shareBtn.type = "button";
        shareBtn.className = "btn btn-ghost btn-compact";
        shareBtn.textContent = "Share";
        shareBtn.setAttribute("aria-label", "Share reply");
        shareBtn.addEventListener("click", () =>
          shareOrCopy({
            text: item.text,
            btn: shareBtn,
            idleLabel: "Share",
            copiedLabel: "Copied",
          })
        );
        actions.appendChild(shareBtn);

        const copyBtn = document.createElement("button");
        copyBtn.type = "button";
        copyBtn.className = "btn btn-ghost btn-compact";
        copyBtn.textContent = "Copy";
        copyBtn.addEventListener("click", () =>
          copyTextWithFeedback(item.text, copyBtn, "Copy", "Copied")
        );
        actions.appendChild(copyBtn);
      }

      if (actions.childNodes.length) {
        head.appendChild(actions);
      }
      card.appendChild(head);

      if (item.status === "working" || item.status === "queued") {
        const statusEl = document.createElement("div");
        statusEl.className = "msg-status";
        statusEl.textContent = item.statusText || "Thinking…";
        card.appendChild(statusEl);

        if (item.status === "working" && item.partialText) {
          const partialEl = document.createElement("div");
          partialEl.className = "msg-body msg-partial";
          renderSafeMarkdown(partialEl, item.partialText);
          card.appendChild(partialEl);
        }
      } else {
        const body = document.createElement("div");
        body.className = "msg-body";
        renderSafeMarkdown(body, item.text || "");
        card.appendChild(body);
      }

      if (
        (item.status === "error" || item.status === "queued" || item.status === "cancelled") &&
        item.question
      ) {
        const retryRow = document.createElement("div");
        retryRow.className = "msg-retry-row";
        const retryBtn = document.createElement("button");
        retryBtn.type = "button";
        retryBtn.className = "btn";
        retryBtn.textContent = "Retry";
        retryBtn.addEventListener("click", () => {
          sendRemoteAsk({
            overrideText: item.question,
            overrideTargetPubkey: item.targetPubkey || null,
            overrideThreadKey: threadKey,
          });
        });
        retryRow.appendChild(retryBtn);
        card.appendChild(retryRow);
      }
      wrap.appendChild(card);

      // Render tappable Syke page cards directly below replies referencing #page=<id>
      if (item.status === "done" && item.text) {
        const pageCardsEl = buildSavedPageCardsEl(item.text);
        if (pageCardsEl) {
          wrap.appendChild(pageCardsEl);
        }
      }
    }
    askThread.appendChild(wrap);
  }
  for (const proposal of threadProposals) {
    askThread.appendChild(buildProposalCardEl(proposal, threadKey, thread));
  }
  if (wasNearBottom) {
    askThread.scrollTop = askThread.scrollHeight;
  }
}

async function startNewThread() {
  clearLoadingRemoteThread();
  const threadKey = getActiveThreadKey();
  const thread = getOrCreateThread(threadKey);
  const nowSec = Math.floor(Date.now() / 1000);
  const hasCurrentTurns = thread.messages.some(
    (m) => m && m.role !== "divider" && m.threadId === thread.threadId
  );
  const nextThreadId = generateThreadId();
  thread.threadId = nextThreadId;
  thread.selectedRemoteThreadId = null;
  if (threadKey === "auto") {
    thread.stickyPeerPubkey = null;
  }
  thread.updatedAt = nowSec;
  if (hasCurrentTurns) {
    thread.messages.push({
      id: `div-${nextThreadId}`,
      role: "divider",
      threadId: nextThreadId,
      ts: nowSec,
    });
  }
  await saveAskThreads(askThreadsState);
  renderPeerPicker();
  renderAskThread({ forceScrollBottom: true });
  if (!isMobileViewport()) askInput.focus();
}

if (newThreadBtn) {
  newThreadBtn.addEventListener("click", startNewThread);
}

clearAskBtn.addEventListener("click", async () => {
  const threadKey = getActiveThreadKey();
  const thread = getOrCreateThread(threadKey);
  if (thread.messages.length && !window.confirm("Clear this thread?")) return;
  const activeTurns = [];
  for (const m of thread.messages) {
    if (m && m.id && activeAskTimers.has(m.id)) {
      clearTimeout(activeAskTimers.get(m.id));
      activeAskTimers.delete(m.id);
    }
    if (
      m &&
      m.role === "syke" &&
      (m.status === "working" || m.status === "queued") &&
      m.id &&
      m.targetPubkey
    ) {
      activeTurns.push(m);
    }
  }
  if (activeTurns.length && activeSocket && pairedDevice) {
    try {
      await activeSocket.ensureConnected(2000);
      for (const m of activeTurns) {
        try {
          sendTaskCancel(activeSocket, pairedDevice, m.targetPubkey, m.id, "user_cancelled");
        } catch {}
      }
    } catch {}
  }
  clearLoadingRemoteThread();
  const preservedRemoteThreads = Array.isArray(thread.remoteThreads)
    ? thread.remoteThreads.slice()
    : [];
  const preservedSyncedAt = Number(thread.syncedAt || 0);
  const freshThread = createEmptyThread(
    threadKey.startsWith("peer:") ? threadKey.slice(5) : null
  );
  freshThread.remoteThreads = preservedRemoteThreads;
  freshThread.syncedAt = preservedSyncedAt;
  askThreadsState.threads[threadKey] = freshThread;
  await saveAskThreads(askThreadsState);
  syncElapsedTicker();
  renderPeerPicker();
  renderAskThread({ forceScrollBottom: true });
});

function buildConversationHistory(
  thread = getActiveThread(),
  { excludeMessageId = null, maxTurns = 10, maxTurnChars = 900, maxTotalChars = 5500 } = {}
) {
  const messages = (thread && Array.isArray(thread.messages) ? thread.messages : []).filter(
    (m) => m && m.threadId === thread.threadId
  );
  const cancelledReqIds = new Set(
    messages.filter((m) => m.role === "syke" && m.status === "cancelled").map((m) => m.id)
  );
  const turns = [];
  for (const m of messages) {
    if (excludeMessageId && m.id === excludeMessageId) break;
    if (!m.text || m.role === "divider") continue;
    if (m.role === "user") {
      if (m.queuedSend) continue;
      if (m.reqId && cancelledReqIds.has(m.reqId)) continue;
      turns.push({ role: "user", text: String(m.text).trim() });
    } else if (m.role === "syke" && m.status === "done") {
      turns.push({
        role: "syke",
        machine: String(m.machine || ""),
        text: String(m.text).trim(),
      });
    }
  }
  const recent = turns.slice(-maxTurns);
  const bounded = [];
  let total = 0;
  for (const t of recent) {
    let text = t.text;
    if (text.length > maxTurnChars) text = `${text.slice(0, maxTurnChars).trimEnd()}…`;
    if (total + text.length > maxTotalChars) {
      const rem = maxTotalChars - total;
      if (rem < 80) break;
      text = `${text.slice(0, rem).trimEnd()}…`;
    }
    const item = { role: t.role, text };
    if (t.machine) item.machine = t.machine;
    bounded.push(item);
    total += text.length;
  }
  return bounded;
}

function scheduleWorkingDeadline(reqId, machineName, threadKey) {
  if (activeAskTimers.has(reqId)) {
    clearTimeout(activeAskTimers.get(reqId));
    activeAskTimers.delete(reqId);
  }
  const timer = setTimeout(async () => {
    activeAskTimers.delete(reqId);
    const found = findAskMessageByReqId(reqId);
    if (found && found.entry.status === "working") {
      found.entry.status = "error";
      found.entry.text = `No progress from ${machineName} after 3 minutes — it may have slept or restarted.`;
      found.entry.partialText = "";
      await saveAskThreads(askThreadsState);
      syncElapsedTicker();
      renderPeerPicker();
      if (getActiveThreadKey() === found.threadKey) renderAskThread();
      await dispatchNextQueuedFollowup(found.threadKey || threadKey);
    }
  }, WORKING_TIMEOUT_MS);
  activeAskTimers.set(reqId, timer);
}

function markSteerMessagesAcked(thread, reqId, steerId = "") {
  if (!thread || !Array.isArray(thread.messages)) return false;
  const cleanSteerId = String(steerId || "").trim();
  let changed = false;
  let matchedSpecific = false;
  if (cleanSteerId) {
    for (const m of thread.messages) {
      if (m && m.role === "user" && m.steered && m.steerId === cleanSteerId) {
        if (m.steerAcked !== true) {
          m.steerAcked = true;
          changed = true;
        }
        matchedSpecific = true;
      }
    }
  }
  if (!matchedSpecific && reqId) {
    for (const m of thread.messages) {
      if (m && m.role === "user" && m.steered && m.reqId === reqId && m.steerAcked === false) {
        m.steerAcked = true;
        changed = true;
      }
    }
  }
  return changed;
}

function findUnackedSteerMessage(thread, reqId, steerId = "") {
  if (!thread || !Array.isArray(thread.messages)) return null;
  const cleanSteerId = String(steerId || "").trim();
  if (cleanSteerId) {
    const exact = thread.messages.find(
      (m) =>
        m &&
        m.role === "user" &&
        m.steered === true &&
        m.steerAcked === false &&
        m.steerId === cleanSteerId
    );
    if (exact) return exact;
  }
  return (
    thread.messages.find(
      (m) =>
        m &&
        m.role === "user" &&
        m.steered === true &&
        m.steerAcked === false &&
        m.reqId === reqId
    ) || null
  );
}

function relocateMessagesAfterSykeTurn(thread, targetMsgs, reqId) {
  if (!thread || !Array.isArray(thread.messages) || !targetMsgs.length || !reqId) return;
  const sykeIdx = thread.messages.findIndex((m) => m && m.role === "syke" && m.id === reqId);
  if (sykeIdx < 0) return;
  const needsMove = targetMsgs.some((m) => {
    const idx = thread.messages.indexOf(m);
    return idx >= 0 && idx < sykeIdx;
  });
  if (!needsMove) return;
  const movedSet = new Set(targetMsgs);
  thread.messages = thread.messages.filter((m) => !movedSet.has(m));
  const nextSykeIdx = thread.messages.findIndex((m) => m && m.role === "syke" && m.id === reqId);
  if (nextSykeIdx >= 0) {
    thread.messages.splice(nextSykeIdx + 1, 0, ...targetMsgs);
  } else {
    thread.messages.push(...targetMsgs);
  }
}

function convertUnackedSteersToQueued(thread, reqId) {
  if (!thread || !Array.isArray(thread.messages) || !reqId) return false;
  let converted = false;
  const moved = [];
  for (const m of thread.messages) {
    if (
      m &&
      m.role === "user" &&
      m.steered === true &&
      m.steerAcked === false &&
      m.reqId === reqId
    ) {
      m.steered = false;
      delete m.steerAcked;
      delete m.steerId;
      delete m.reqId;
      m.queuedSend = true;
      m.queuedId = m.id;
      moved.push(m);
      converted = true;
    }
  }
  if (moved.length) {
    relocateMessagesAfterSykeTurn(thread, moved, reqId);
  }
  return converted;
}

async function promoteMissedSteerMessage(threadKey, thread, steerMsg, missedReqId) {
  if (!thread || !steerMsg || !steerMsg.steered || steerMsg.steerAcked !== false) return;
  steerMsg.steered = false;
  delete steerMsg.steerAcked;
  delete steerMsg.steerId;
  delete steerMsg.reqId;
  steerMsg.queuedSend = true;
  steerMsg.queuedId = steerMsg.id;
  relocateMessagesAfterSykeTurn(thread, [steerMsg], missedReqId);
  await saveAskThreads(askThreadsState);
  if (getActiveThreadKey() === threadKey) renderAskThread();
  const otherWorking = (Array.isArray(thread.messages) ? thread.messages : []).some(
    (m) =>
      m &&
      m.role === "syke" &&
      m.threadId === thread.threadId &&
      m.status === "working" &&
      m.id !== missedReqId
  );
  if (!otherWorking) {
    await sendRemoteAsk({
      overrideText: steerMsg.text,
      overrideTargetPubkey: steerMsg.queuedTargetPubkey || null,
      overrideThreadKey: threadKey,
      existingUserMsgId: steerMsg.id,
      overridePageContext:
        steerMsg.queuedPageContext !== undefined ? steerMsg.queuedPageContext : null,
    });
  }
}

async function dispatchNextQueuedFollowup(threadKey) {
  const key = threadKeyForPeer(threadKey);
  const thread = askThreadsState.threads && askThreadsState.threads[key];
  if (!thread || hasWorkingTurnInThread(thread)) return;
  const nextQueued = thread.messages.find(
    (m) => m && m.role === "user" && m.queuedSend && m.threadId === thread.threadId
  );
  if (!nextQueued) return;
  await sendRemoteAsk({
    overrideText: nextQueued.text,
    overrideTargetPubkey: nextQueued.queuedTargetPubkey || null,
    overrideThreadKey: key,
    existingUserMsgId: nextQueued.id,
    overridePageContext: nextQueued.queuedPageContext || null,
  });
}

async function cancelRemoteAsk(reqId) {
  const found = findAskMessageByReqId(reqId);
  if (!found) return;
  const { threadKey, entry } = found;
  if (entry.status !== "working" && entry.status !== "queued") return;

  if (activeAskTimers.has(reqId)) {
    clearTimeout(activeAskTimers.get(reqId));
    activeAskTimers.delete(reqId);
  }

  const targetPk = entry.targetPubkey;
  const partial = String(entry.partialText || "").trim();
  entry.status = "cancelled";
  entry.statusText = "Stopped";
  entry.partialText = "";
  entry.text = partial ? `${partial}\n\nStopped before completion.` : "Stopped.";
  entry.ts = Math.floor(Date.now() / 1000);

  if (activeSocket && pairedDevice && targetPk) {
    try {
      await activeSocket.ensureConnected();
      sendTaskCancel(activeSocket, pairedDevice, targetPk, reqId, "user_cancelled");
    } catch {}
  }

  await saveAskThreads(askThreadsState);
  syncElapsedTicker();
  renderPeerPicker();
  if (getActiveThreadKey() === threadKey) renderAskThread();
  await dispatchNextQueuedFollowup(threadKey);
}

function snapshotCurrentPageContext() {
  if (!attachPageContext || !activeCard) return null;
  return {
    page_id: cardKey(activeCard),
    title: String(activeCard.title || "").slice(0, 140),
    source_machine: String(activeCard.source_machine || "").slice(0, 80),
    source_ref: String(activeCard.source_ref || "").slice(0, 140),
  };
}

async function sendRemoteAsk({
  overrideText = null,
  overrideTargetPubkey = null,
  overrideThreadKey = null,
  existingUserMsgId = null,
  overridePageContext = undefined,
} = {}) {
  if (!activeSocket || !pairedDevice) return;
  const q = overrideText !== null ? String(overrideText).trim() : askInput.value.trim();
  if (!q) return;

  const threadKey = overrideThreadKey ? threadKeyForPeer(overrideThreadKey) : getActiveThreadKey();
  const thread = getOrCreateThread(threadKey);

  if (overrideText === null) {
    askInput.value = "";
    askInput.style.height = "auto";
  }

  // Mid-flight Steer: only send live `task/steer` to v2 peers advertising `capabilities.steer === true`.
  // Legacy peers (or offline sockets) queue cleanly as `queuedSend: true` so nothing is ever silently dropped!
  const activeWorking = !existingUserMsgId ? hasWorkingTurnInThread(thread) : null;
  if (activeWorking) {
    const steerTargetPk = activeWorking.targetPubkey || thread.stickyPeerPubkey;
    if (steerTargetPk && peerSupportsSteer(steerTargetPk)) {
      const steerId = crypto.randomUUID
        ? crypto.randomUUID()
        : `st-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`;
      try {
        await activeSocket.ensureConnected(2500);
        sendTaskSteer(activeSocket, pairedDevice, steerTargetPk, {
          contextId: activeWorking.threadId || thread.threadId,
          reqId: activeWorking.id,
          steerId,
          message: q,
          mode: "steer",
        });
        const nowSec = Math.floor(Date.now() / 1000);
        const steerMsg = {
          id: `${steerId}-u`,
          role: "user",
          threadId: thread.threadId,
          reqId: activeWorking.id,
          steerId,
          text: q,
          steered: true,
          steerAcked: false,
          queuedTargetPubkey: overrideTargetPubkey || steerTargetPk || null,
          queuedPageContext:
            overridePageContext !== undefined ? overridePageContext : snapshotCurrentPageContext(),
          ts: nowSec,
        };
        const activeIdx = thread.messages.indexOf(activeWorking);
        if (activeIdx >= 0) {
          thread.messages.splice(activeIdx, 0, steerMsg);
        } else {
          thread.messages.push(steerMsg);
        }
        activeWorking.statusText = "Steering…";
        activeWorking.lastHeartbeatMs = Date.now();
        thread.updatedAt = nowSec;
        scheduleWorkingDeadline(
          activeWorking.id,
          activeWorking.machine || "your paired machine",
          threadKey
        );
        await saveAskThreads(askThreadsState);
        if (getActiveThreadKey() === threadKey) renderAskThread({ forceScrollBottom: true });
        return;
      } catch {}
    }

    const queuedId =
      crypto.randomUUID
        ? crypto.randomUUID()
        : `q-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`;
    const nowSec = Math.floor(Date.now() / 1000);
    thread.messages.push({
      id: `${queuedId}-u`,
      role: "user",
      threadId: thread.threadId,
      text: q,
      ts: nowSec,
      queuedSend: true,
      queuedId,
      queuedTargetPubkey: overrideTargetPubkey || null,
      queuedPageContext:
        overridePageContext !== undefined ? overridePageContext : snapshotCurrentPageContext(),
    });
    thread.updatedAt = nowSec;
    await saveAskThreads(askThreadsState);
    if (getActiveThreadKey() === threadKey) renderAskThread({ forceScrollBottom: true });
    return;
  }

  const peers = getAskablePeers();
  const explicitPeerPk =
    overrideTargetPubkey || (threadKey.startsWith("peer:") ? threadKey.slice(5) : null);
  const target = explicitPeerPk
    ? peers.find((p) => p.pubkey === explicitPeerPk) ||
      (threadKey === "auto" ? pickAutoTargetPeer(thread) : null)
    : pickAutoTargetPeer(thread);
  if (!target) {
    peerHint.textContent = "No paired machine available to answer.";
    return;
  }

  // Keep Auto sticky to the thread's answering machine
  if (threadKey === "auto") {
    thread.stickyPeerPubkey = target.pubkey;
  }

  // Capture prior conversation in THIS thread BEFORE pushing the new user turn
  const conversation = buildConversationHistory(thread, { excludeMessageId: existingUserMsgId });

  const reqId = crypto.randomUUID ? crypto.randomUUID() : `ask-${Date.now()}`;
  const nowMs = Date.now();
  const nowSec = Math.floor(nowMs / 1000);
  const sykeEntry = {
    id: reqId,
    role: "syke",
    threadId: thread.threadId,
    machine: target.name,
    targetPubkey: target.pubkey,
    question: q,
    status: "working",
    statusText: `Encrypted → waiting for ${target.name}…`,
    partialText: "",
    lastSeq: 0,
    text: "",
    ts: nowSec,
    startedAtMs: nowMs,
    lastHeartbeatMs: nowMs,
  };

  // Mutate thread synchronously before any await so concurrent dispatches cannot double-send
  if (existingUserMsgId) {
    const uIdx = thread.messages.findIndex((m) => m && m.id === existingUserMsgId);
    if (uIdx >= 0) {
      const uMsg = thread.messages[uIdx];
      uMsg.queuedSend = false;
      delete uMsg.queuedId;
      delete uMsg.queuedTargetPubkey;
      delete uMsg.queuedPageContext;
      uMsg.reqId = reqId;
      thread.messages.splice(uIdx + 1, 0, sykeEntry);
    } else {
      thread.messages.push({ id: `${reqId}-u`, role: "user", threadId: thread.threadId, reqId, text: q, ts: nowSec });
      thread.messages.push(sykeEntry);
    }
  } else {
    thread.messages.push({ id: `${reqId}-u`, role: "user", threadId: thread.threadId, reqId, text: q, ts: nowSec });
    thread.messages.push(sykeEntry);
  }
  thread.updatedAt = nowSec;
  await saveAskThreads(askThreadsState);
  syncElapsedTicker();
  renderPeerPicker();
  if (getActiveThreadKey() === threadKey) renderAskThread({ forceScrollBottom: true });

  const payload = {
    jsonrpc: "2.0",
    method: "message/send",
    id: reqId,
    request_id: reqId,
    context_id: thread.threadId,
    question: q,
    sender_name: pairedDevice.deviceName || "Browser",
    params: {
      message: {
        role: "user",
        messageId: reqId,
        contextId: thread.threadId,
        parts: [{ kind: "text", text: q }],
      },
    },
  };
  if (conversation.length) {
    payload.conversation = conversation;
  }
  const pageCtx =
    overridePageContext !== undefined ? overridePageContext : snapshotCurrentPageContext();
  if (pageCtx) {
    payload.page_context = pageCtx;
  }

  // If no working ACK arrives within 10 seconds, calmly mark queued (with Cancel/Retry)
  const ackTimer = setTimeout(async () => {
    const found = findAskMessageByReqId(reqId);
    if (found && found.entry.status === "working" && !found.entry.acked) {
      found.entry.status = "queued";
      found.entry.statusText = `Queued for ${target.name} — will answer automatically when it wakes.`;
      await saveAskThreads(askThreadsState);
      syncElapsedTicker();
      renderPeerPicker();
      if (getActiveThreadKey() === found.threadKey) renderAskThread();
    }
  }, ACK_TIMEOUT_MS);
  activeAskTimers.set(reqId, ackTimer);

  try {
    const staleSocket =
      !activeSocket.ws ||
      activeSocket.ws.readyState !== WebSocket.OPEN ||
      Date.now() - Number(activeSocket.lastActivityMs || 0) > 45_000;
    if (staleSocket && reconnectPairedFn) {
      await reconnectPairedFn({ forceReconnect: true });
    } else {
      await activeSocket.ensureConnected();
    }
    wrapAndSendEnvelope(activeSocket, pairedDevice, target.pubkey, "task/request", payload, 3600);
  } catch (err) {
    // One clean reconnect retry in case a mobile OS silently dropped the underlying TCP socket
    try {
      if (reconnectPairedFn) {
        await reconnectPairedFn({ forceReconnect: true });
        wrapAndSendEnvelope(activeSocket, pairedDevice, target.pubkey, "task/request", payload, 3600);
        return;
      }
    } catch {}
    clearTimeout(ackTimer);
    activeAskTimers.delete(reqId);
    const found = findAskMessageByReqId(reqId);
    if (found && found.entry.status !== "cancelled") {
      found.entry.status = "error";
      found.entry.text = `Could not reach your relay (${err.message || err}). Tap Retry once back online.`;
      await saveAskThreads(askThreadsState);
      syncElapsedTicker();
      renderPeerPicker();
      if (getActiveThreadKey() === found.threadKey) renderAskThread();
    }
  }
}

askSendBtn.addEventListener("click", () => sendRemoteAsk());
askInput.addEventListener("focus", () => {
  if (isMobileViewport()) {
    document.body.classList.add("keyboard-open");
    setTimeout(() => {
      syncMobileViewportHeight();
      askThread.scrollTop = askThread.scrollHeight;
    }, 120);
  }
});
askInput.addEventListener("blur", () => {
  setTimeout(() => {
    const ae = document.activeElement;
    if (ae === askInput) return;
    if (ae && ae.matches && ae.matches("input, textarea")) return;
    document.body.classList.remove("keyboard-open");
    syncMobileViewportHeight();
  }, 80);
});
if (askThread) {
  askThread.addEventListener("pointerdown", (ev) => {
    const target = ev && ev.target;
    if (target && typeof target.closest === "function" && target.closest(".proposal-card")) {
      proposalCardPointerDown = true;
    }
  });
  const clearProposalPointer = () => {
    if (!proposalCardPointerDown) return;
    proposalCardPointerDown = false;
    if (deferredAskThreadRender) {
      setTimeout(() => {
        if (deferredAskThreadRender && !proposalCardPointerDown && !getActiveProposalInput()) {
          deferredAskThreadRender = false;
          renderAskThread();
        }
      }, 60);
    }
  };
  document.addEventListener("pointerup", clearProposalPointer);
  document.addEventListener("pointercancel", clearProposalPointer);

  askThread.addEventListener("focusin", (ev) => {
    const target = ev && ev.target;
    if (!target || !target.matches || !target.matches(".proposal-input")) return;
    if (isMobileViewport()) {
      document.body.classList.add("keyboard-open");
      setTimeout(() => {
        syncMobileViewportHeight();
        if (typeof target.scrollIntoView === "function") {
          target.scrollIntoView({ block: "nearest", behavior: "smooth" });
        }
      }, 120);
    }
  });
  askThread.addEventListener("focusout", (ev) => {
    const target = ev && ev.target;
    if (!target || !target.matches || !target.matches(".proposal-input")) return;
    setTimeout(() => {
      const ae = document.activeElement;
      if (!ae || !(ae.matches && ae.matches("input, textarea"))) {
        document.body.classList.remove("keyboard-open");
        syncMobileViewportHeight();
      }
      if (deferredAskThreadRender && !proposalCardPointerDown && !getActiveProposalInput()) {
        deferredAskThreadRender = false;
        renderAskThread();
      }
    }, 80);
  });
}
askInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    sendRemoteAsk();
  }
});
askInput.addEventListener("input", () => {
  askInput.style.height = "auto";
  askInput.style.height = `${Math.min(120, askInput.scrollHeight)}px`;
});

// --- Roster Ingestion ---

async function applyOwnerRosterClaims(claims) {
  if (!claims || typeof claims !== "object") return;
  const seq = Number(claims.roster_seq || 0);
  if (seq < Number(peerRoster.rosterSeq || 0)) return;

  let revokedChanged = false;
  if (claims.revoked && typeof claims.revoked === "object") {
    for (const rpk of Object.keys(claims.revoked)) {
      const lc = String(rpk).toLowerCase();
      if (!revokedPubkeys.has(lc)) {
        revokedPubkeys.add(lc);
        revokedChanged = true;
      }
    }
  }
  if (revokedChanged) await saveRevokedPubkeys(revokedPubkeys);

  const nextDevices = { ...(peerRoster.devices || {}) };
  if (claims.devices && typeof claims.devices === "object") {
    for (const [dpk, info] of Object.entries(claims.devices)) {
      const lc = String(dpk).toLowerCase();
      if (!info || typeof info !== "object") continue;
      if (revokedPubkeys.has(lc)) {
        delete nextDevices[lc];
        continue;
      }
      const prev = nextDevices[lc] || {};
      nextDevices[lc] = {
        ...prev,
        pubkey: lc,
        name: String(info.name || prev.name || lc.slice(0, 12)),
        os: String(info.os || prev.os || "unknown"),
        is_admin: Boolean(info.is_admin),
        last_seen_at: Math.max(Number(prev.last_seen_at || 0), Number(info.paired_at || 0)),
      };
    }
  }
  for (const rpk of revokedPubkeys) {
    delete nextDevices[rpk];
  }
  peerRoster = { rosterSeq: seq, devices: nextDevices };
  await savePeerRoster(peerRoster);
  renderPeerPicker();
}

// --- Paired Viewer Runtime (Strict Pass-0 Ordering + Serialized Dispatch) ---

function handleSelfRevokedIfNeeded(device, mySession) {
  if (mySession !== sessionGen || !device) return false;
  const selfPk = String(device.devicePubkey || device.pubkey || "").toLowerCase();
  if (!revokedPubkeys.has(selfPk)) return false;
  if (activeSocket) {
    activeSocket.close();
    activeSocket = null;
  }
  reconnectPairedFn = null;
  clearLoadingRemoteThread();
  closeAllOverlays();
  pairedDevice = null;
  activeCard = null;
  setAppMode("home");
  setHeaderPageInfo("");
  hideAllCardSubBoxes();
  const isMobile = isMobileOrTabletDevice();
  showUnpairedControls({ pageId: pendingPostPairPageId || null, openManualOnDesktop: true });
  showCard({
    eyebrow: "Device disconnected",
    dotState: "warn",
    heading: "This device was disconnected.",
    body: isMobile
      ? "Access for this device was revoked from a paired machine. Open Pair device in Syke on your computer (or run syke peers pair --browser), then scan the QR code to link again."
      : "Access for this device was revoked from a paired machine. Open Syke on this computer, or paste a fresh pairing link below to link again.",
  });
  return true;
}

async function activatePairedViewer(
  device,
  { requestedPageId = null, initialAskDeepLink = null, mySession = sessionGen } = {}
) {
  pairedDevice = device;
  setAppMode("paired");
  initPairedPushNotifications(device).catch(() => {});
  await requestPersistentStorage();
  if (mySession !== sessionGen) return;

  seenEnvelopeIds = await loadSeenIds();
  revokedPubkeys = await loadRevokedPubkeys();
  peerRoster = await loadPeerRoster();
  savedPages = await loadCachedCards();
  askThreadsState = await loadAskThreads();
  if (mySession !== sessionGen) return;

  // Restore last active thread selection if that peer is still paired
  if (askThreadsState.activeKey && askThreadsState.activeKey.startsWith("peer:")) {
    selectedPeerKey = askThreadsState.activeKey.slice(5);
  } else {
    selectedPeerKey = "auto";
  }

  // Sweep stale unfinished spinners across all threads (>3m since last heartbeat) into clean retryable errors
  const nowSecBoot = Math.floor(Date.now() / 1000);
  const timeoutSec = Math.floor(WORKING_TIMEOUT_MS / 1000);
  let sweptStale = false;
  for (const [tKey, thread] of Object.entries(askThreadsState.threads || {})) {
    if (!thread || !Array.isArray(thread.messages)) continue;
    for (let i = 0; i < thread.messages.length; i += 1) {
      const m = thread.messages[i];
      if (!m || m.role !== "syke") continue;
      if (m.status === "working" || m.status === "queued") {
        const lastBeatSec = Math.floor(Number(m.lastHeartbeatMs || Number(m.ts || 0) * 1000) / 1000);
        if (nowSecBoot - lastBeatSec > timeoutSec) {
          if (!m.question && i > 0 && thread.messages[i - 1] && thread.messages[i - 1].role === "user") {
            m.question = thread.messages[i - 1].text;
          }
          m.status = "error";
          m.partialText = "";
          m.text = `No reply received from ${m.machine || "your paired machine"} — tap Retry to ask again.`;
          sweptStale = true;
        } else if (m.status === "working") {
          scheduleWorkingDeadline(m.id, m.machine || "your paired machine", tKey);
        }
      }
    }
  }
  if (sweptStale) await saveAskThreads(askThreadsState);
  syncElapsedTicker();
  syncMobileViewportHeight();

  if (handleSelfRevokedIfNeeded(device, mySession)) return;

  renderPagesList();
  renderPeerPicker();
  renderAskThread({ forceScrollBottom: true });

  // Open requested `#page=<id>`, or last viewed page, or newest saved page — full screen first!
  let initialCard = null;
  if (requestedPageId) {
    initialCard = findCardByPageId(requestedPageId);
    if (!initialCard) {
      pendingDeepLinkPageId = requestedPageId;
      hideAllCardSubBoxes();
      showCard({
        eyebrow: "Syncing page",
        dotState: "warn",
        heading: "Fetching your saved page…",
        body: "Connecting to your encrypted drop-box to unlock this page on your device.",
      });
    }
  } else {
    const lastId = await loadLastPageId();
    if (mySession !== sessionGen) return;
    initialCard = (lastId && findCardByPageId(lastId)) || savedPages[0] || null;
  }

  if (initialCard) {
    openSavedPageCard(initialCard, {
      updateHash: !requestedPageId && !initialAskDeepLink,
      closeDrawer: false,
    });
  } else if (!requestedPageId) {
    setHeaderPageInfo("Saved pages", `${device.deviceName}`);
    hideAllCardSubBoxes();
    howPrivateDetails.hidden = false;
    showCard({
      eyebrow: `Linked · ${device.deviceName}`,
      dotState: "live",
      heading: "Ready for your pages.",
      body: "Save any HTML page on a paired machine with `syke page save ./index.html`, or open Ask Syke.",
    });
  }

  const skBytes = new Uint8Array(device.skHex.match(/.{2}/g).map((h) => parseInt(h, 16)));
  const sock = new BrowserRelaySocket(device.relayWs, skBytes, { autoReconnect: true });
  activeSocket = sock;

  const controlFilter = () => ({
    kinds: [30078],
    authors: [device.ownerPubkey],
    limit: 50,
  });
  const inboxFilter = () => ({
    kinds: [1059],
    "#p": [device.devicePubkey],
    since: Math.max(0, Math.floor(Date.now() / 1000) - 30 * 86400),
    limit: 200,
  });

  let inboxSubscribed = false;
  const subscribePass1Inbox = () => {
    if (mySession !== sessionGen || activeSocket !== sock) return;
    if (handleSelfRevokedIfNeeded(device, mySession)) return;
    if (pass0FallbackTimer) {
      clearTimeout(pass0FallbackTimer);
      pass0FallbackTimer = null;
    }
    if (inboxSubscribed) return;
    inboxSubscribed = true;
    try {
      sock.subscribe("syke-inbox", inboxFilter());
      probeAllPeers();
      if (askDrawer.classList.contains("open") || document.body.dataset.mobileView === "ask") {
        requestThreadSyncForActiveTarget({ force: false });
      }
    } catch {}
  };

  const handleRelayMessage = async (msg) => {
    if (mySession !== sessionGen || activeSocket !== sock) return;

    // Strict Pass-0 barrier: wait for owner roster/revocations EOSE before Pass-1 inbox!
    if (msg[0] === "EOSE" && msg[1] === "syke-control") {
      subscribePass1Inbox();
      return;
    }

    if (msg[0] === "EOSE" && msg[1] === "syke-inbox" && pendingDeepLinkPageId) {
      const missingId = pendingDeepLinkPageId;
      setTimeout(() => {
        if (
          mySession === sessionGen &&
          pendingDeepLinkPageId === missingId &&
          !findCardByPageId(missingId)
        ) {
          hideAllCardSubBoxes();
          showCard({
            eyebrow: "Page not found",
            dotState: "warn",
            heading: "This saved page isn't here yet.",
            body: "It may have expired, been removed, or not finished syncing from your paired machine. Tap Pages to open another saved page.",
          });
        }
      }, 2500);
      return;
    }

    if (msg[0] !== "EVENT" || !msg[2]) return;
    const evt = msg[2];

    // Pass-0 owner control events (syke-roster / syke-revocation)
    if (evt.kind === 30078) {
      const roster = verifyOwnerRosterEvent(device.ownerPubkey, evt);
      if (roster) {
        await applyOwnerRosterClaims(roster);
        handleSelfRevokedIfNeeded(device, mySession);
        return;
      }
      const revPk = verifyOwnerRevocationCert(device.ownerPubkey, JSON.stringify(evt));
      if (revPk && !revokedPubkeys.has(revPk)) {
        revokedPubkeys.add(revPk);
        await saveRevokedPubkeys(revokedPubkeys);
        renderPeerPicker();
        handleSelfRevokedIfNeeded(device, mySession);
      }
      return;
    }

    if (evt.kind !== 1059) return;
    try {
      const res = unwrapGiftWrapEvent(device, evt);
      if (!res) return;
      const { senderPubkey, envelope } = res;
      if (!verifyEnvelopeCert(device, senderPubkey, envelope, revokedPubkeys)) return;
      if (envelope.id && seenEnvelopeIds.has(envelope.id)) return;
      if (envelope.id) {
        seenEnvelopeIds.add(envelope.id);
        await saveSeenIds(seenEnvelopeIds);
      }
      if (mySession !== sessionGen) return;

      const type = canonicalMessageType(envelope.type);
      const sentAt = Number(envelope.sent_at || 0);
      const payload = await resolveBlobRefPayload(envelope.payload);
      if (mySession !== sessionGen) return;
      const senderLc = String(senderPubkey).toLowerCase();

      if (type === "device/revoke" && payload) {
        const verifiedPk =
          senderLc === String(device.ownerPubkey).toLowerCase()
            ? String(payload.revoked_pubkey || "").toLowerCase()
            : verifyOwnerRevocationCert(device.ownerPubkey, payload.revocation_cert_json);
        if (verifiedPk) {
          revokedPubkeys.add(verifiedPk);
          await saveRevokedPubkeys(revokedPubkeys);
          renderPeerPicker();
          handleSelfRevokedIfNeeded(device, mySession);
        }
        return;
      }

      if (type === "peer/roster" && payload && payload.roster_event_json) {
        const roster = verifyOwnerRosterEvent(device.ownerPubkey, payload.roster_event_json);
        if (roster) {
          await applyOwnerRosterClaims(roster);
          handleSelfRevokedIfNeeded(device, mySession);
        }
        return;
      }

      if (type === "peer/card" && payload) {
        const prev = (peerRoster.devices && peerRoster.devices[senderLc]) || {};
        peerRoster.devices[senderLc] = {
          ...prev,
          pubkey: senderLc,
          name: String(payload.name || prev.name || senderLc.slice(0, 12)),
          os: String(payload.os || prev.os || "unknown"),
          capabilities:
            payload.capabilities && typeof payload.capabilities === "object"
              ? parsePeerCapabilities(payload.capabilities)
              : parsePeerCapabilities(prev.capabilities),
          active_projects: Array.isArray(payload.active_projects)
            ? payload.active_projects
            : prev.active_projects || [],
          last_seen_at: Math.max(
            Number(prev.last_seen_at || 0),
            sentAt || Math.floor(Date.now() / 1000)
          ),
        };
        await savePeerRoster(peerRoster);
        renderPeerPicker();
        return;
      }

      if (type === "peer/pong" && payload) {
        const pingId = String(payload.ping_id || "");
        const rec = activePingBatch.get(pingId);
        const rttMs = rec ? Math.max(1, Date.now() - rec.sentAtMs) : 50;
        peerLiveRttMs.set(senderLc, { rttMs, atMs: Date.now() });
        const prev = (peerRoster.devices && peerRoster.devices[senderLc]) || {};
        peerRoster.devices[senderLc] = {
          ...prev,
          pubkey: senderLc,
          name: String(payload.name || prev.name || senderLc.slice(0, 12)),
          os: String(payload.os || prev.os || "unknown"),
          capabilities:
            payload.capabilities && typeof payload.capabilities === "object"
              ? parsePeerCapabilities({ ...(prev.capabilities || {}), ...payload.capabilities })
              : parsePeerCapabilities(prev.capabilities || { remote_ask: true }),
          last_seen_at: Math.floor(Date.now() / 1000),
        };
        await savePeerRoster(peerRoster);
        renderPeerPicker();
        return;
      }

      if (type === "page/card" && payload && payload.sha256) {
        const incoming = { ...payload, _ts: sentAt || Math.floor(Date.now() / 1000) };
        const incomingId = cardKey(incoming);
        const prevOpenId = activeCard ? cardKey(activeCard) : "";
        const prevOpenSha = activeCard ? String(activeCard.sha256 || "") : "";

        savedPages = mergeSavedPages(savedPages, incoming);
        await saveCachedCards(savedPages);
        if (mySession !== sessionGen) return;
        renderPagesList();
        if (askDrawer.classList.contains("open")) {
          renderAskThreadSafe();
        }

        // Only act on the card that actually won monotonic page_rev merge!
        const winning = findCardByPageId(incomingId);
        if (!winning || winning.sha256 !== incoming.sha256) return;

        if (
          pendingDeepLinkPageId &&
          (incomingId.toLowerCase() === pendingDeepLinkPageId.toLowerCase() ||
            String(winning.sha256).toLowerCase().startsWith(pendingDeepLinkPageId.toLowerCase()))
        ) {
          openSavedPageCard(winning, { updateHash: true, closeDrawer: false });
          return;
        }

        if (prevOpenId && incomingId === prevOpenId && winning.sha256 !== prevOpenSha) {
          pendingUpdatedCard = winning;
          pageUpdatePill.hidden = false;
          return;
        }

        if (!activeCard && !pendingDeepLinkPageId && savedPages.length > 0) {
          openSavedPageCard(savedPages[0], { updateHash: true, closeDrawer: false });
        }
        return;
      }

      if (type === "page/delete" && payload) {
        const targetSha = String(payload.sha256 || "").toLowerCase();
        const targetId = String(payload.card_id || "").toLowerCase();
        await evictSavedPageLocally(targetId, targetSha);
        return;
      }

      if (type === "thread/sync_res" && payload) {
        const peerInfo = (peerRoster.devices && peerRoster.devices[senderLc]) || {};
        const peerMachine = String(
          payload.machine || peerInfo.name || device.hostName || "Machine"
        );
        const singlePeerMode = getAskablePeers().length <= 1;
        const merged = mergeRemoteThreadSync(askThreadsState, senderLc, peerMachine, payload, {
          singlePeerMode,
        });
        const syncedTid = String(payload.thread_id || payload.latest_thread_id || "").trim();
        let clearedLoading = false;
        if (
          loadingRemoteThreadId &&
          (!syncedTid ||
            syncedTid === loadingRemoteThreadId ||
            loadingRemoteThreadId === getActiveThread().threadId)
        ) {
          clearLoadingRemoteThread();
          clearedLoading = true;
        }
        if (merged.changed) {
          for (const tKey of merged.updatedThreadKeys) {
            const thr = askThreadsState.threads && askThreadsState.threads[tKey];
            if (!thr) continue;
            if (Array.isArray(thr.proposals)) {
              for (const prop of thr.proposals) {
                if (!prop || !prop.id) continue;
                const effStatus = effectiveProposalStatus(prop);
                const pendingRec = pendingProposalActions.get(prop.id);
                if (!pendingRec) {
                  if (effStatus !== "pending") {
                    proposalErrors.delete(prop.id);
                  }
                  continue;
                }
                const advancedPastOauth = [
                  "applying",
                  "applied",
                  "failed",
                  "rejected",
                  "expired",
                ].includes(effStatus);
                const isTerminal = ["applied", "failed", "rejected", "expired"].includes(effStatus);
                const shouldClear =
                  pendingRec.decision === "oauth_input"
                    ? advancedPastOauth || (effStatus === "awaiting_oauth" && !prop.oauth_needs_input)
                    : pendingRec.decision === "reject"
                      ? isTerminal
                      : effStatus !== "pending";
                if (shouldClear) {
                  clearPendingProposalAction(prop.id);
                  proposalErrors.delete(prop.id);
                }
              }
            }
            if (!Array.isArray(thr.messages)) continue;
            for (const m of thr.messages) {
              if (
                m &&
                m.role === "syke" &&
                m.id &&
                activeAskTimers.has(m.id) &&
                m.status !== "working" &&
                m.status !== "queued"
              ) {
                clearTimeout(activeAskTimers.get(m.id));
                activeAskTimers.delete(m.id);
              }
            }
          }
          await saveAskThreads(askThreadsState);
          syncElapsedTicker();
          renderPeerPicker();
          if (merged.updatedThreadKeys.includes(getActiveThreadKey()) || clearedLoading) {
            renderAskThreadSafe();
          }
        } else if (clearedLoading) {
          renderAskThreadSafe();
        }
        return;
      }

      if (type === "control/result" && payload) {
        const singlePeerMode = getAskablePeers().length <= 1;
        const merged = mergeControlResult(askThreadsState, senderLc, payload, {
          singlePeerMode,
        });
        const pid = (merged.proposal && merged.proposal.id) || merged.proposalId || "";
        if (pid) {
          clearPendingProposalAction(pid);
          if (merged.error) {
            proposalErrors.set(pid, merged.error);
          } else {
            proposalErrors.delete(pid);
          }
        }
        if (merged.changed) {
          await saveAskThreads(askThreadsState);
          if (merged.updatedThreadKeys.includes(getActiveThreadKey())) {
            if (!merged.proposal || !updateProposalCardInPlace(merged.proposal)) {
              renderAskThreadSafe();
            }
          }
        } else if (pid && merged.error) {
          const activeThr = getActiveThread();
          const existingProp =
            activeThr && Array.isArray(activeThr.proposals)
              ? activeThr.proposals.find((p) => p && p.id === pid)
              : null;
          if (!existingProp || !updateProposalCardInPlace(existingProp)) {
            renderAskThreadSafe();
          }
        }
        return;
      }

      if (type === "task/update" && payload) {
        const reqId = String(payload.request_id || payload.req_id || payload.id || "");
        const found = findAskMessageByReqId(reqId);
        if (found) {
          const { threadKey, thread, entry } = found;
          const expectedPk = String(entry.targetPubkey || "").toLowerCase();
          if (expectedPk && senderLc && senderLc !== expectedPk) return;

          if (payload.steer_missed === true) {
            if (entry.status !== "cancelled") {
              const missedSteerId =
                typeof payload.steer_id === "string" ? payload.steer_id.trim() : "";
              const missedMsg = findUnackedSteerMessage(thread, reqId, missedSteerId);
              if (missedMsg) {
                await promoteMissedSteerMessage(threadKey, thread, missedMsg, reqId);
              }
            }
            return;
          }

          if (entry.status === "done" || entry.status === "cancelled") return;
          const stateVal = String(
            (payload.status && payload.status.state) || payload.state || "working"
          ).toLowerCase();
          if (stateVal === "canceled" || stateVal === "cancelled") {
            if (activeAskTimers.has(reqId)) {
              clearTimeout(activeAskTimers.get(reqId));
              activeAskTimers.delete(reqId);
            }
            entry.status = "cancelled";
            entry.statusText = "Stopped";
            entry.partialText = "";
            entry.text = String((payload.status && payload.status.message) || "Stopped.");
            await saveAskThreads(askThreadsState);
            syncElapsedTicker();
            renderPeerPicker();
            if (getActiveThreadKey() === threadKey) renderAskThreadSafe();
            await dispatchNextQueuedFollowup(threadKey);
            return;
          }

          let steerAckChanged = false;
          if (
            payload.steered === true ||
            (typeof payload.steer_id === "string" && payload.steer_id.trim())
          ) {
            steerAckChanged = markSteerMessagesAcked(
              thread,
              reqId,
              typeof payload.steer_id === "string" ? payload.steer_id : ""
            );
          }

          const streamRes = applyMonotonicStreamUpdate(
            { partialText: entry.partialText || "", lastSeq: Number(entry.lastSeq || 0) },
            payload,
            MAX_PARTIAL_TEXT_CHARS
          );
          if (!streamRes.accepted) {
            if (steerAckChanged) {
              await saveAskThreads(askThreadsState);
              if (getActiveThreadKey() === threadKey) renderAskThreadSafe();
            }
            return;
          }
          const wasWorking = entry.status === "working";
          const prevMachine = entry.machine;
          entry.lastSeq = streamRes.lastSeq;
          entry.acked = true;
          entry.status = "working";
          entry.lastHeartbeatMs = Date.now();
          if (!entry.startedAtMs) {
            entry.startedAtMs = Number(entry.ts || Math.floor(Date.now() / 1000)) * 1000;
          }
          entry.machine = payload.machine || entry.machine;
          const machineChanged = entry.machine !== prevMachine;
          if (threadKey === "auto" && entry.threadId === thread.threadId && senderLc) {
            thread.stickyPeerPubkey = senderLc;
          }
          const nextStatus =
            (payload.status && payload.status.message) ||
            payload.status_text ||
            payload.progress ||
            payload.message ||
            `${entry.machine || "Syke"} is thinking…`;
          entry.statusText = String(nextStatus);

          if (
            streamRes.steered === true ||
            Boolean(streamRes.steerId) ||
            entry.statusText === "Steering…" ||
            entry.statusText === "Queued follow-up…"
          ) {
            if (markSteerMessagesAcked(thread, reqId, streamRes.steerId || "")) {
              steerAckChanged = true;
            }
          }

          const incomingPartial =
            typeof payload.partial_text === "string"
              ? payload.partial_text
              : payload.status && typeof payload.status.partial_text === "string"
                ? payload.status.partial_text
                : null;
          if (streamRes.partialText !== (entry.partialText || "")) {
            entry.partialText = streamRes.partialText.slice(0, MAX_PARTIAL_TEXT_CHARS);
          } else if (
            incomingPartial === null &&
            typeof payload.delta === "string" &&
            payload.delta &&
            typeof payload.offset !== "number"
          ) {
            entry.partialText = `${entry.partialText || ""}${payload.delta}`.slice(
              0,
              MAX_PARTIAL_TEXT_CHARS
            );
          }

          // Reset the working idle deadline on EVERY received task/update heartbeat
          scheduleWorkingDeadline(reqId, entry.machine || "your paired machine", threadKey);
          await saveAskThreads(askThreadsState);
          syncElapsedTicker();
          if (!wasWorking || machineChanged) {
            renderPeerPicker();
          }
          if (getActiveThreadKey() === threadKey) {
            if (wasWorking && !machineChanged && !steerAckChanged) {
              if (!updateAskBubbleInPlace(entry)) renderAskThreadSafe();
            } else {
              renderAskThreadSafe();
            }
          }
        }
        return;
      }

      if (type === "task/result" && payload) {
        const reqId = String(payload.request_id || payload.req_id || payload.id || "");
        const found = findAskMessageByReqId(reqId);
        if (found) {
          const expectedPk = String(found.entry.targetPubkey || "").toLowerCase();
          if (expectedPk && senderLc && senderLc !== expectedPk) {
            return;
          }
        }
        if (activeAskTimers.has(reqId)) {
          clearTimeout(activeAskTimers.get(reqId));
          activeAskTimers.delete(reqId);
        }
        const isCanceled = Boolean(
          payload.canceled ||
            (payload.metadata && payload.metadata.canceled) ||
            ["canceled", "cancelled"].includes(
              String(
                payload.state ||
                  (payload.task && payload.task.status && payload.task.status.state) ||
                  (payload.metadata && payload.metadata.state) ||
                  ""
              ).toLowerCase()
            )
        );
        const machine = payload.machine || device.hostName || "Machine";
        const resolvedStatus = isCanceled ? "cancelled" : payload.ok ? "done" : "error";
        const text = isCanceled
          ? "Stopped."
          : payload.ok
            ? String(payload.answer || "")
            : `Error from ${machine}: ${payload.error || "Request failed"}`;
        let targetThreadKey = null;
        if (found) {
          const { threadKey, thread, entry } = found;
          targetThreadKey = threadKey;
          if (entry.status === "cancelled") {
            return;
          }
          entry.status = resolvedStatus;
          if (isCanceled) {
            entry.statusText = "Stopped";
          }
          entry.machine = machine;
          entry.text = text;
          entry.partialText = "";
          entry.ts = sentAt || Math.floor(Date.now() / 1000);
          thread.updatedAt = entry.ts;
          if (threadKey === "auto" && entry.threadId === thread.threadId && senderLc) {
            thread.stickyPeerPubkey = senderLc;
          }
          if (!isCanceled) {
            convertUnackedSteersToQueued(thread, reqId);
          }
        } else {
          const incomingCtxId = String(
            payload.context_id ||
              (payload.metadata && payload.metadata.context_id) ||
              payload.contextId ||
              (payload.task && payload.task.contextId) ||
              ""
          ).trim();
          const ctxThreadKey = findThreadKeyByContextId(incomingCtxId);
          if (isCanceled && !ctxThreadKey) {
            return;
          }
          if (ctxThreadKey) {
            targetThreadKey = ctxThreadKey;
          } else {
            const peerKey = threadKeyForPeer(senderLc);
            targetThreadKey =
              askThreadsState.threads && askThreadsState.threads[peerKey] ? peerKey : "auto";
          }
          const thread = getOrCreateThread(targetThreadKey);
          const ts = sentAt || Math.floor(Date.now() / 1000);
          thread.messages.push({
            id: reqId || `ans-${Date.now()}`,
            role: "syke",
            threadId: incomingCtxId || thread.threadId,
            machine,
            targetPubkey: senderLc,
            status: resolvedStatus,
            text,
            ts,
          });
          thread.updatedAt = ts;
        }
        await saveAskThreads(askThreadsState);
        syncElapsedTicker();
        renderPeerPicker();
        if (getActiveThreadKey() === targetThreadKey) renderAskThreadSafe();
        if (targetThreadKey) {
          await dispatchNextQueuedFollowup(targetThreadKey);
        }
      }
    } catch {}
  };

  // Serialize every WebSocket frame sequentially so revocations never race same-burst envelopes!
  let msgChain = Promise.resolve();
  sock.onMessage((msg) => {
    msgChain = msgChain.then(() => handleRelayMessage(msg)).catch(() => {});
  });

  const connectAndSubscribe = async ({ forceReconnect = false } = {}) => {
    if (mySession !== sessionGen || activeSocket !== sock) return;
    try {
      if (forceReconnect) {
        await sock.reconnectNow();
      } else {
        await sock.ensureConnected();
      }
      if (mySession !== sessionGen || activeSocket !== sock) return;
      inboxSubscribed = false;
      sock.subscribe("syke-control", controlFilter());
      if (pass0FallbackTimer) clearTimeout(pass0FallbackTimer);
      pass0FallbackTimer = setTimeout(() => {
        subscribePass1Inbox();
      }, 3000);
    } catch {
      updateLiveDotIndicator();
    }
  };
  reconnectPairedFn = connectAndSubscribe;
  if (initialAskDeepLink) {
    await applyAskDeepLink(initialAskDeepLink);
  }
  await connectAndSubscribe();
}

// Single module-level visibility/online hooks (no listener stacking across mode transitions!)
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "hidden") {
    lastHiddenAtMs = Date.now();
    return;
  }
  if (document.visibilityState === "visible") {
    checkForAppUpdate({ allowAutoReload: true });
    if (appMode === "paired" && reconnectPairedFn) {
      const hiddenMs = lastHiddenAtMs ? Date.now() - lastHiddenAtMs : 0;
      const stale =
        hiddenMs > 5000 ||
        !activeSocket ||
        !activeSocket.ws ||
        Date.now() - Number(activeSocket.lastActivityMs || 0) > 30_000;
      Promise.resolve(reconnectPairedFn({ forceReconnect: stale }))
        .then(() => requestThreadSyncForActiveTarget({ force: true }))
        .catch(() => {});
    }
  }
});
window.addEventListener("online", () => {
  if (appMode === "paired" && reconnectPairedFn) {
    reconnectPairedFn({ forceReconnect: true });
  }
});

syncPagesBtn.addEventListener("click", async () => {
  if (appMode !== "paired" || !reconnectPairedFn) return;
  syncPagesBtn.textContent = "Syncing…";
  try {
    await reconnectPairedFn({ forceReconnect: true });
  } catch {}
  setTimeout(() => {
    syncPagesBtn.textContent = "Sync";
  }, 900);
});

let pushRegistration = null;
let pushSubscribed = false;

function pushSupportedInBrowser() {
  return (
    typeof navigator !== "undefined" &&
    "serviceWorker" in navigator &&
    typeof window !== "undefined" &&
    "PushManager" in window &&
    "Notification" in window
  );
}

function updatePushNotifyButton(label, { disabled = false, hidden = false } = {}) {
  if (!pushNotifyBtn) return;
  pushNotifyBtn.hidden = Boolean(hidden);
  pushNotifyBtn.disabled = Boolean(disabled);
  pushNotifyBtn.textContent = label;
}

async function openPushNotificationTarget(payload) {
  if (!payload || typeof payload !== "object" || appMode !== "paired") {
    return { handled: false, kind: "none", threadId: "" };
  }
  const rawUrl = String(payload.url || "").trim();
  const hashIdx = rawUrl.indexOf("#");
  const parsedUrl = hashIdx >= 0 ? parseHashParams(rawUrl.slice(hashIdx)) : null;

  // Page card notifications open the saved page directly instead of the Ask drawer.
  if (parsedUrl && parsedUrl.page) {
    openPageByIdFromChat(parsedUrl.page);
    return { handled: true, kind: "page", threadId: "" };
  }

  const senderPk = String(payload.senderPubkey || (parsedUrl && parsedUrl.peer) || "")
    .trim()
    .toLowerCase();
  const targetThreadId = String(payload.threadId || (parsedUrl && parsedUrl.thread) || "").trim();

  let switchedPeer = false;
  if (senderPk && !revokedPubkeys.has(senderPk)) {
    const peers = getAskablePeers();
    if (peers.some((p) => p.pubkey === senderPk)) {
      selectedPeerKey = senderPk;
      askThreadsState.activeKey = threadKeyForPeer(senderPk);
      getOrCreateThread(askThreadsState.activeKey);
      switchedPeer = true;
    } else if (peers.length === 1) {
      selectedPeerKey = peers[0].pubkey;
      askThreadsState.activeKey = threadKeyForPeer(peers[0].pubkey);
      getOrCreateThread(askThreadsState.activeKey);
      switchedPeer = true;
    }
  }
  if (!switchedPeer && targetThreadId) {
    const matchedKey = findThreadKeyByContextId(targetThreadId);
    if (matchedKey) {
      selectedPeerKey = matchedKey.startsWith("peer:") ? matchedKey.slice(5) : "auto";
      askThreadsState.activeKey = matchedKey;
      switchedPeer = true;
    }
  }

  if (targetThreadId) {
    toggleAskDrawer(true, { skipSync: true });
    await selectRemoteThread(targetThreadId);
  } else {
    if (switchedPeer) {
      await saveAskThreads(askThreadsState);
    }
    toggleAskDrawer(true);
  }
  return { handled: true, kind: "thread", threadId: targetThreadId };
}

async function applyAskDeepLink(parsed) {
  if (appMode !== "paired" || !parsed || !parsed.ask) return false;
  const prefill = formatSharedAskPrefill({
    q: parsed.q,
    title: parsed.title,
    url: parsed.url,
  });
  const hasThreadTarget = Boolean(parsed.thread || parsed.peer);
  if (hasThreadTarget) {
    await openPushNotificationTarget({
      threadId: parsed.thread,
      senderPubkey: parsed.peer,
    });
  } else {
    toggleAskDrawer(true);
  }
  if (prefill && askInput) {
    // Prefill ONLY — NEVER auto-send so untrusted links cannot trigger actions (CSRF/injection wall).
    askInput.value = prefill;
    askInput.dispatchEvent(new Event("input"));
    try {
      askInput.focus();
    } catch {}
  }
  if (String(parsed.raw || "").includes("?")) {
    replaceHashSilently("#/ask");
  }
  return true;
}

async function initPairedPushNotifications(paired) {
  if (!pushNotifyBtn || !paired || !paired.relayHttp || !paired.skHex) return;
  if (!pushSupportedInBrowser()) {
    const isIOS =
      /iPad|iPhone|iPod/.test(navigator.userAgent) ||
      (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
    const isStandalone =
      window.matchMedia("(display-mode: standalone)").matches || Boolean(navigator.standalone);
    if (isIOS && !isStandalone) {
      updatePushNotifyButton("Alerts (Add to Home Screen)", { disabled: true, hidden: false });
    } else {
      updatePushNotifyButton("Alerts: Off", { hidden: true });
    }
    return;
  }
  try {
    pushRegistration = await navigator.serviceWorker.register("./sw.js", {
      scope: "./",
      type: "module",
    });
    if (!swMessageListenerBound) {
      swMessageListenerBound = true;
      navigator.serviceWorker.addEventListener("message", async (evt) => {
        const payload = evt && evt.data;
        const msgType = payload && payload.type;
        if (msgType === "syke_push_wakeup" || msgType === "syke_push_open") {
          let navResult = { handled: false, kind: "none", threadId: "" };
          if (msgType === "syke_push_open") {
            navResult = await openPushNotificationTarget(payload);
          }
          if (appMode === "paired" && reconnectPairedFn && navResult.kind !== "page") {
            const syncTid = navResult.threadId || "";
            Promise.resolve(reconnectPairedFn({ forceReconnect: false }))
              .then(() => requestThreadSyncForActiveTarget({ force: true, threadId: syncTid }))
              .catch(() => {});
          }
        }
      });
    }
    const existingSub = await pushRegistration.pushManager.getSubscription();
    pushSubscribed = Boolean(existingSub);
    updatePushNotifyButton(pushSubscribed ? "Alerts: On" : "Alerts: Off", {
      disabled: false,
      hidden: false,
    });
    if (existingSub) {
      registerRelayPushSubscription(paired.relayHttp, paired.skHex, existingSub).catch(() => {});
    }
  } catch {
    updatePushNotifyButton("Alerts: Off", { hidden: true });
  }
}

if (pushNotifyBtn) {
  pushNotifyBtn.addEventListener("click", async () => {
    if (appMode !== "paired" || !pairedDevice || !pairedDevice.relayHttp || !pairedDevice.skHex) {
      return;
    }
    if (!pushSupportedInBrowser()) return;
    updatePushNotifyButton("Updating…", { disabled: true, hidden: false });
    try {
      const reg =
        pushRegistration ||
        (await navigator.serviceWorker.register("./sw.js", { scope: "./", type: "module" }));
      pushRegistration = reg;
      const existingSub = await reg.pushManager.getSubscription();
      if (existingSub && pushSubscribed) {
        const ep = existingSub.endpoint || "";
        await unregisterRelayPushSubscription(pairedDevice.relayHttp, pairedDevice.skHex, ep).catch(
          () => {}
        );
        await existingSub.unsubscribe().catch(() => {});
        pushSubscribed = false;
        updatePushNotifyButton("Alerts: Off", { disabled: false, hidden: false });
        return;
      }
      const perm = await Notification.requestPermission();
      if (perm !== "granted") {
        pushSubscribed = false;
        updatePushNotifyButton("Alerts: Blocked", { disabled: false, hidden: false });
        return;
      }
      const vapidPub = await fetchRelayVapidPublicKey(pairedDevice.relayHttp);
      const sub =
        existingSub ||
        (await reg.pushManager.subscribe({
          userVisibleOnly: true,
          applicationServerKey: base64UrlToUint8Array(vapidPub),
        }));
      await registerRelayPushSubscription(pairedDevice.relayHttp, pairedDevice.skHex, sub);
      pushSubscribed = true;
      updatePushNotifyButton("Alerts: On", { disabled: false, hidden: false });
    } catch (err) {
      pushSubscribed = false;
      updatePushNotifyButton("Alerts: Retry", { disabled: false, hidden: false });
      pushNotifyBtn.title = (err && err.message) || "Failed to update push alerts";
    }
  });
}

unpairBtn.addEventListener("click", async () => {
  if (!window.confirm("Disconnect this device and remove its Syke keys from this browser?")) return;
  if (pairedDevice && pairedDevice.relayHttp && pairedDevice.skHex) {
    try {
      const reg = pushRegistration || (pushSupportedInBrowser() ? await navigator.serviceWorker.getRegistration("./") : null);
      const sub = reg ? await reg.pushManager.getSubscription() : null;
      await unregisterRelayPushSubscription(
        pairedDevice.relayHttp,
        pairedDevice.skHex,
        sub ? sub.endpoint : ""
      );
      if (sub) await sub.unsubscribe().catch(() => {});
    } catch {}
  }
  if (activeSocket) activeSocket.close();
  await idbClearAll();
  window.location.hash = "";
  window.location.reload();
});

// --- Built-In Camera QR Scanner & Pairing Flow (Zero Copy-Paste) ---

async function startQrScanner() {
  stopQrScanner();
  if (!navigator.mediaDevices || typeof navigator.mediaDevices.getUserMedia !== "function") {
    showUnpairedControls({ pageId: pendingPostPairPageId || null, openManualOnDesktop: true });
    manualCodeDetails.open = true;
    showCard({
      eyebrow: "Camera unavailable",
      dotState: "warn",
      heading: "Camera isn't available here.",
      body: isMobileOrTabletDevice()
        ? "Use a browser with camera access on your phone, or enter the pairing code manually below."
        : "Open Syke on this computer, or paste a pairing link or sp2_… code below.",
    });
    return;
  }

  qrCtaBox.hidden = true;
  desktopCtaBox.hidden = true;
  iosGuideBox.hidden = true;
  handoffBox.hidden = true;
  qrScanBox.hidden = false;
  qrScanStatus.textContent = "Opening camera…";

  try {
    qrStream = await navigator.mediaDevices.getUserMedia({
      video: {
        facingMode: { ideal: "environment" },
        width: { ideal: 1280 },
        height: { ideal: 1280 },
      },
      audio: false,
    });
    qrVideo.setAttribute("playsinline", "");
    qrVideo.setAttribute("webkit-playsinline", "");
    qrVideo.muted = true;
    qrVideo.srcObject = qrStream;
    await qrVideo.play();
    qrScanStatus.textContent = "Point at the pairing QR code…";

    const ctx = qrCanvas.getContext("2d", { willReadFrequently: true });
    const nativeDetector =
      typeof window.BarcodeDetector === "function"
        ? new window.BarcodeDetector({ formats: ["qr_code"] })
        : null;
    let tick = 0;
    let scanningBusy = false;

    const handleDecodedText = (rawText) => {
      const candidate = extractInviteCodeFromInput(rawText);
      if (candidate && candidate.startsWith("sp2_")) {
        stopQrScanner();
        executePairing(candidate);
        return true;
      }
      qrScanStatus.textContent = "Not a Syke pairing QR — point at your paired machine's screen…";
      return false;
    };

    qrScanTimer = setInterval(async () => {
      if (!qrStream || scanningBusy || qrVideo.readyState < 2 || !qrVideo.videoWidth) return;
      scanningBusy = true;
      tick += 1;
      try {
        // 1. Try hardware-accelerated native BarcodeDetector first when available
        if (nativeDetector) {
          try {
            const codes = await nativeDetector.detect(qrVideo);
            for (const c of codes) {
              if (c && c.rawValue && handleDecodedText(c.rawValue)) return;
            }
          } catch {}
        }

        // 2. Alternate high-res center reticle crop (up to 960x960) & full frame for jsQR!
        const vw = qrVideo.videoWidth;
        const vh = qrVideo.videoHeight;
        let sx = 0;
        let sy = 0;
        let sw = vw;
        let sh = vh;
        if (tick % 2 === 1) {
          const side = Math.floor(Math.min(vw, vh) * 0.72);
          sx = Math.floor((vw - side) / 2);
          sy = Math.floor((vh - side) / 2);
          sw = side;
          sh = side;
        }
        const scale = Math.min(1, 960 / Math.max(sw, sh));
        const w = Math.max(1, Math.floor(sw * scale));
        const h = Math.max(1, Math.floor(sh * scale));
        qrCanvas.width = w;
        qrCanvas.height = h;
        ctx.drawImage(qrVideo, sx, sy, sw, sh, 0, 0, w, h);
        const imgData = ctx.getImageData(0, 0, w, h);
        const found = jsQR(imgData.data, w, h, { inversionAttempts: "attemptBoth" });
        if (found && found.data) {
          handleDecodedText(found.data);
        }
      } finally {
        scanningBusy = false;
      }
    }, 110);
  } catch (err) {
    stopQrScanner();
    showUnpairedControls({ pageId: pendingPostPairPageId || null, openManualOnDesktop: true });
    showCard({
      eyebrow: "Camera access needed",
      dotState: "warn",
      heading: "Allow camera access to scan QR.",
      body: "Allow camera permission in your browser settings to scan the pairing QR code, or open manual entry below.",
      error: (err && err.message) || "",
    });
  }
}

function scrubPairingFromUrl() {
  const current = parseHashParams(window.location.hash, window.location.search);
  const searchParams = new URLSearchParams(window.location.search || "");
  const hasSearchPair = Boolean(searchParams.get("p") || searchParams.get("pair"));
  const hasHashPair = Boolean(current.pair);
  if (!hasSearchPair && !hasHashPair) return;
  const targetPageId = pendingPostPairPageId || current.page || "";
  const nextUrl = targetPageId
    ? `${window.location.pathname}#page=${encodeURIComponent(targetPageId)}`
    : `${window.location.pathname}`;
  replaceHashSilently(nextUrl);
}

function cancelActivePairing({ returnToHome = true } = {}) {
  if (activePairAbortController) {
    try {
      activePairAbortController.abort();
    } catch {}
    activePairAbortController = null;
  }
  pendingPairCode = null;
  sasBox.hidden = true;
  if (!returnToHome) return;
  setAppMode("home");
  hideAllCardSubBoxes();
  howPrivateDetails.hidden = false;
  const isMobile = isMobileOrTabletDevice();
  showUnpairedControls({ pageId: pendingPostPairPageId || null, openManualOnDesktop: true });
  showCard({
    eyebrow: "Private Reader",
    dotState: "live",
    heading: "Your pages, unlocked on your device.",
    body: isMobile
      ? "Open Pair device in Syke on your computer (or run syke peers pair --browser), then point your camera at the QR code."
      : "Open Syke locally on this computer, or link this browser to read your encrypted pages from anywhere.",
  });
}

async function executePairing(rawInvite) {
  stopQrScanner();
  const currentParsed = parseHashParams(window.location.hash, window.location.search);
  if (!pendingPostPairPageId && currentParsed.page) {
    pendingPostPairPageId = currentParsed.page;
  }
  const code = extractInviteCodeFromInput(rawInvite);
  if (!code) {
    const isMobile = isMobileOrTabletDevice();
    showUnpairedControls({ pageId: pendingPostPairPageId || null, openManualOnDesktop: true });
    manualCodeDetails.open = true;
    showCard({
      eyebrow: "Pairing",
      dotState: "err",
      heading: "Invalid pairing code",
      body: isMobile
        ? "Open Pair device in Syke on your computer (or run syke peers pair --browser) and scan the pairing QR code."
        : "Open Pair device in Syke on your computer (or run syke peers pair --browser) and paste the pairing link or sp2_… code below.",
      error: isMobile
        ? "Please scan a valid Syke pairing QR code."
        : "Please paste a valid Syke pairing link or sp2_… code.",
    });
    return;
  }

  // Scrub `#pair=...` / `?p=...` from the URL bar right when pairing starts so refresh never replays the nonce.
  scrubPairingFromUrl();

  if (activePairAbortController) {
    try {
      activePairAbortController.abort();
    } catch {}
  }
  const controller = new AbortController();
  activePairAbortController = controller;

  setAppMode("pair");
  hideAllCardSubBoxes();
  showCard({
    eyebrow: "Linking device",
    dotState: "warn",
    heading: "Connecting to your paired machine…",
    body: "Creating a private revocable key directly on this device.",
  });

  try {
    const paired = await startBrowserPairing(
      code,
      ({ sas, hostName }) => {
        sasCode.textContent = sas;
        sasLabel.textContent = `Confirm this exact 6-digit code matches ${hostName}:`;
        sasBox.hidden = false;
        showCard({
          eyebrow: "Approve pairing",
          dotState: "warn",
          heading: `Confirm on ${hostName}`,
          body: `Approve in the Pair device window (or terminal) on ${hostName} once the 6-digit code matches.`,
        });
      },
      { signal: controller.signal }
    );
    if (activePairAbortController === controller) {
      activePairAbortController = null;
    }
    sasBox.hidden = true;
    pairCodeInput.value = "";
    const targetPageId = pendingPostPairPageId || null;
    pendingPostPairPageId = null;
    replaceHashSilently(
      targetPageId
        ? `${window.location.pathname}#page=${encodeURIComponent(targetPageId)}`
        : `${window.location.pathname}#/pages`
    );
    await activatePairedViewer(paired, { requestedPageId: targetPageId });
  } catch (err) {
    if (activePairAbortController === controller) {
      activePairAbortController = null;
    }
    if (err && err.name === "AbortError") {
      return;
    }
    hideAllCardSubBoxes();
    const isMobile = isMobileOrTabletDevice();
    showUnpairedControls({ pageId: pendingPostPairPageId || null, openManualOnDesktop: true });
    showCard({
      eyebrow: "Pairing did not complete",
      dotState: "err",
      heading: "Could not link this device",
      body: isMobile
        ? "Open Pair device in Syke on your computer for a fresh 5-minute QR code (or run syke peers pair --browser), then scan again."
        : "Open Pair device in Syke on your computer for a fresh 5-minute pairing code (or run syke peers pair --browser), then paste it below.",
      error: err.message || String(err),
    });
  }
}

if (sasCancelBtn) {
  sasCancelBtn.addEventListener("click", () => cancelActivePairing({ returnToHome: true }));
}

startQrScanBtn.addEventListener("click", startQrScanner);
openHandoffScanBtn.addEventListener("click", startQrScanner);
stopQrScanBtn.addEventListener("click", () => {
  stopQrScanner();
  showUnpairedControls({ pageId: pendingPostPairPageId || null, openManualOnDesktop: true });
});
desktopLinkBrowserBtn.addEventListener("click", () => {
  manualCodeDetails.hidden = false;
  manualCodeDetails.open = true;
  manualCodeGuide.hidden = false;
  pairCodeInput.focus();
  if (typeof pairCodeInput.select === "function") {
    pairCodeInput.select();
  }
});
desktopCopyPageLinkBtn.addEventListener("click", () => {
  copyTextWithFeedback(window.location.href, desktopCopyPageLinkBtn, "Copy link", "Copied");
});

// Universal PWA install support for Android & Desktop Chromium browsers
window.addEventListener("beforeinstallprompt", (e) => {
  e.preventDefault();
  deferredInstallPrompt = e;
  if (installPwaBtn) installPwaBtn.hidden = false;
});
window.addEventListener("appinstalled", () => {
  deferredInstallPrompt = null;
  if (installPwaBtn) installPwaBtn.hidden = true;
});
if (installPwaBtn) {
  installPwaBtn.addEventListener("click", async () => {
    if (!deferredInstallPrompt) return;
    try {
      await deferredInstallPrompt.prompt();
      await deferredInstallPrompt.userChoice;
    } catch {}
    deferredInstallPrompt = null;
    installPwaBtn.hidden = true;
  });
}

pairSubmitBtn.addEventListener("click", () => executePairing(pairCodeInput.value));
pairCodeInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter") executePairing(pairCodeInput.value);
});

pairInSafariAnywayBtn.addEventListener("click", () => {
  if (pendingPairCode) {
    executePairing(pendingPairCode);
  } else {
    startQrScanner();
  }
});

copyPageHandoffBtn.addEventListener("click", () => {
  copyTextWithFeedback(window.location.href, copyPageHandoffBtn, "Copy link", "Copied");
});

// --- Sandbox Messaging ---

window.addEventListener("message", (event) => {
  if (event.source !== sandboxFrame.contentWindow) return;
  const data = event.data || {};
  if (data.type === "syke-sandbox-ready") {
    // Authenticate per-render nonce so an outgoing untrusted page can NEVER steal the next page!
    if (
      pendingHtml !== null &&
      pendingRenderNonce &&
      data.nonce === pendingRenderNonce &&
      sandboxFrame.contentWindow
    ) {
      const htmlToRender = pendingHtml;
      const nonce = pendingRenderNonce;
      pendingHtml = null;
      pendingRenderNonce = null;
      sandboxFrame.contentWindow.postMessage(
        { type: "syke-render", html: htmlToRender, nonce },
        "*"
      );
      cardWrap.hidden = true;
      sandboxFrame.style.display = "block";
    }
  } else if (data.type === "syke-open-link" && typeof data.href === "string") {
    if (/^https?:\/\//i.test(data.href)) {
      toastHref.href = data.href;
      toastHref.textContent = data.href;
      linkToast.hidden = false;
    }
  }
});

toastClose.addEventListener("click", () => {
  linkToast.hidden = true;
});

copyShareLinkBtn.addEventListener("click", () => {
  if (activeShareUrl) {
    copyTextWithFeedback(activeShareUrl, copyShareLinkBtn, "Copy link", "Copied");
  }
});

// --- Hash Navigation Across Modes ---

let suppressHashBoot = false;

function replaceHashSilently(nextHash) {
  try {
    suppressHashBoot = true;
    history.replaceState(null, "", nextHash);
  } catch {} finally {
    setTimeout(() => {
      suppressHashBoot = false;
    }, 0);
  }
}

window.addEventListener("hashchange", () => {
  if (suppressHashBoot) return;
  const parsed = parseHashParams(window.location.hash);
  // Fast in-session switch between saved pages when already paired
  if (appMode === "paired" && parsed.page && !parsed.b && !parsed.k && !parsed.pair) {
    const match = findCardByPageId(parsed.page);
    if (match) {
      openSavedPageCard(match, { updateHash: false, closeDrawer: true });
    } else {
      pendingDeepLinkPageId = parsed.page;
      hideAllCardSubBoxes();
      showCard({
        eyebrow: "Syncing page",
        dotState: "warn",
        heading: "Fetching your saved page…",
        body: "Checking your encrypted drop-box for this saved page.",
      });
      if (reconnectPairedFn) reconnectPairedFn();
    }
    return;
  }
  // Fast in-session Ask deep-link (`#/ask?q=...&title=...&url=...` or push target) when paired
  if (appMode === "paired" && parsed.ask && !parsed.b && !parsed.k && !parsed.pair) {
    applyAskDeepLink(parsed);
    return;
  }
  // Mode transition (e.g., opening #b=..., #pair=..., or #page=... in same tab): clean teardown + reboot
  teardownSession();
  boot();
});

function isFreshPairingCode(rawPair, existingDevice = null, nowSec = Math.floor(Date.now() / 1000)) {
  const code = extractInviteCodeFromInput(rawPair);
  if (!code || !code.startsWith("sp2_")) return false;
  try {
    const inv = decodePairingCode(code);
    if (inv.expiresAt <= nowSec) return false;
    if (
      existingDevice &&
      existingDevice.inviteNonce &&
      String(existingDevice.inviteNonce).toLowerCase() === String(inv.nonce || "").toLowerCase()
    ) {
      return false;
    }
    return true;
  } catch {
    return false;
  }
}

// --- Standalone PWA Self-Update & Cache-Busted 1-Tap Reload ---

function stripCacheBusterFromUrl() {
  try {
    const u = new URL(window.location.href);
    if (!u.searchParams.has("_v")) return false;
    u.searchParams.delete("_v");
    const qs = u.searchParams.toString();
    const nextUrl = `${u.pathname}${qs ? `?${qs}` : ""}${u.hash || ""}`;
    replaceHashSilently(nextUrl);
    return true;
  } catch {
    return false;
  }
}

function forceCacheBustedReload(tag = "") {
  const cleanTag =
    String(tag || "")
      .trim()
      .replace(/[^A-Za-z0-9_-]/g, "")
      .slice(0, 24) || String(Date.now());
  try {
    const u = new URL(window.location.href);
    u.searchParams.set("_v", cleanTag);
    window.location.replace(u.toString());
  } catch {
    const hash = window.location.hash || "";
    const path = window.location.pathname || "/";
    window.location.replace(`${path}?_v=${encodeURIComponent(cleanTag)}${hash}`);
  }
}

function readMetaBuildSha() {
  try {
    const meta = document.querySelector('meta[name="syke-build"]');
    return meta ? String(meta.getAttribute("content") || "").trim() : "";
  } catch {
    return "";
  }
}

function applyBuildShaDisplay(sha) {
  const clean = String(sha || "").trim();
  if (!clean) return;
  currentBuildSha = clean;
  if (buildShaCard) buildShaCard.textContent = clean.slice(0, 8);
  if (proofCommit) proofCommit.textContent = clean.slice(0, 8);
  if (proofSourceLink) {
    proofSourceLink.href = `https://github.com/saxenauts/syke/tree/${clean}/viewer`;
  }
}

function alreadyAutoReloadedForSha(sha) {
  try {
    return Boolean(sha && sessionStorage.getItem(AUTO_RELOAD_SHA_KEY) === sha);
  } catch {
    return false;
  }
}

function markAutoReloadedForSha(sha) {
  try {
    if (sha) sessionStorage.setItem(AUTO_RELOAD_SHA_KEY, sha);
  } catch {}
}

function isAppIdleForAutoReload() {
  if (anyThreadHasWorkingTurn()) return false;
  if (askInput && String(askInput.value || "").trim()) return false;
  if (activePairAbortController || qrStream || appMode === "pair" || appMode === "friend") {
    return false;
  }
  if (pairCodeInput && String(pairCodeInput.value || "").trim()) return false;
  return true;
}

function showAppUpdatePills(sha = "") {
  const shortSha = String(sha || availableUpdateSha || "").trim().slice(0, 8);
  const title = shortSha
    ? `Update available (${shortSha}) — tap to reload`
    : "Update available — tap to reload";
  for (const pill of [appUpdatePill, pagesUpdatePill, askUpdatePill]) {
    if (!pill) continue;
    pill.hidden = false;
    pill.title = title;
  }
}

async function checkForAppUpdate({ allowAutoReload = false, force = false } = {}) {
  const nowMs = Date.now();
  if (!force && lastUpdateCheckMs && nowMs - lastUpdateCheckMs < UPDATE_CHECK_MIN_INTERVAL_MS) {
    return false;
  }
  if (updateCheckInFlight) return false;
  updateCheckInFlight = true;
  lastUpdateCheckMs = nowMs;
  try {
    const resp = await fetch(`./version.json?t=${Date.now()}`, { cache: "no-store" });
    if (!resp.ok) return false;
    const v = await resp.json();
    const remoteSha = v && v.sha ? String(v.sha).trim() : "";
    if (!remoteSha) return false;
    if (!bootBuildSha) {
      bootBuildSha = remoteSha;
      applyBuildShaDisplay(remoteSha);
      return false;
    }
    if (remoteSha !== bootBuildSha) {
      availableUpdateSha = remoteSha;
      if (allowAutoReload && isAppIdleForAutoReload() && !alreadyAutoReloadedForSha(remoteSha)) {
        markAutoReloadedForSha(remoteSha);
        forceCacheBustedReload(remoteSha.slice(0, 8));
        return true;
      }
      showAppUpdatePills(remoteSha);
      return true;
    }
    return false;
  } catch {
    return false;
  } finally {
    updateCheckInFlight = false;
  }
}

function handleAppUpdateClick() {
  const tag =
    availableUpdateSha && !alreadyAutoReloadedForSha(availableUpdateSha)
      ? availableUpdateSha.slice(0, 8)
      : String(Date.now());
  forceCacheBustedReload(tag);
}

for (const pill of [appUpdatePill, pagesUpdatePill, askUpdatePill]) {
  if (pill) pill.addEventListener("click", handleAppUpdateClick);
}
for (const btn of [pwaReloadBtn, pagesReloadBtn, askReloadBtn]) {
  if (btn) btn.addEventListener("click", () => forceCacheBustedReload());
}

// --- Boot Sequence ---

async function boot() {
  const mySession = sessionGen;
  stripCacheBusterFromUrl();
  initTheme();

  if (!bootBuildSha) {
    const metaSha = readMetaBuildSha();
    if (metaSha) {
      bootBuildSha = metaSha;
      applyBuildShaDisplay(metaSha);
    }
  }
  checkForAppUpdate({ allowAutoReload: true, force: !lastUpdateCheckMs });

  const isIPadOrIOS =
    /iPad|iPhone|iPod/.test(navigator.userAgent) ||
    (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  const isStandalone =
    window.matchMedia("(display-mode: standalone)").matches || Boolean(navigator.standalone);
  if (pwaReloadBtn) {
    pwaReloadBtn.hidden = !isStandalone;
  }

  const parsed = parseHashParams(window.location.hash);

  // Mode 1: Private Friend Link (`#b=...` or `#k=...`) — STRICT READ-ONLY ISOLATION
  // Enter friend mode even on malformed/truncated `#b=` so it NEVER falls through to paired workspace!
  let { b, r, k } = parsed;
  if (b || k) {
    setAppMode("friend");
    hideAllCardSubBoxes();
    if (!b || !HEX64_RE.test(b)) {
      showCard({
        eyebrow: "Invalid private link",
        dotState: "err",
        heading: "This private link looks incomplete",
        body: "Part of the link was cut off during copy-paste. Ask the sender for the complete link.",
      });
      return;
    }

    const storeKey = `syke_blob_${b}`;
    if (k) {
      try {
        sessionStorage.setItem(storeKey, JSON.stringify({ b, r, k }));
      } catch {}
      replaceHashSilently(`#b=${encodeURIComponent(b)}&r=${encodeURIComponent(r)}`);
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
      showCard({
        eyebrow: "Unlock key missing",
        dotState: "err",
        heading: "Need the full private link",
        body: "The unlock key isn't present in this tab session. Ask the sender to resend the complete link.",
      });
      return;
    }
    let relayUrl;
    try {
      relayUrl = normalizeRelayUrl(r);
    } catch (err) {
      showCard({
        eyebrow: "Blocked relay",
        dotState: "err",
        heading: "Refused insecure relay URL",
        body: "Private links require an HTTPS storage host.",
        error: err.message,
      });
      return;
    }
    activeShareUrl = `${window.location.origin}${window.location.pathname}#b=${b}&r=${encodeURIComponent(r)}&k=${k}`;
    try {
      await openEncryptedBlob(b, relayUrl, k, { isFriend: true });
    } catch (err) {
      if (mySession !== sessionGen) return;
      showCard({
        eyebrow: "Could not unlock page",
        dotState: "err",
        heading: "Private page unavailable",
        body: "This link may have expired or been removed by the sender.",
        error: err.message || String(err),
      });
    }
    return;
  }

  // Mode 2: Already-Paired Device (unless revoked or user explicitly opened a fresh `?p=` / `#pair=` link)
  // Still preserves 1-scan iOS Home Screen handoff: an expired or already-used `?p=...` bookmark
  // falls straight into saved pages without re-pairing!
  try {
    const existing = await loadPairedDevice();
    if (mySession !== sessionGen) return;
    if (existing) {
      const existingPk = String(existing.devicePubkey || existing.pubkey || "").toLowerCase();
      const storedRevoked = await loadRevokedPubkeys();
      if (mySession !== sessionGen) return;
      const isSelfRevoked = Boolean(existingPk && storedRevoked.has(existingPk));
      const hasFreshPair = Boolean(parsed.pair && isFreshPairingCode(parsed.pair, existing));

      if (isSelfRevoked) {
        if (parsed.pair) {
          await idbClearAll();
          if (mySession !== sessionGen) return;
        } else {
          revokedPubkeys = storedRevoked;
          handleSelfRevokedIfNeeded(existing, mySession);
          return;
        }
      } else if (!hasFreshPair) {
        if (window.location.search) {
          replaceHashSilently(
            parsed.page
              ? `${window.location.pathname}#page=${encodeURIComponent(parsed.page)}`
              : parsed.ask
                ? `${window.location.pathname}#/${parsed.raw}`
                : `${window.location.pathname}#/pages`
          );
        }
        await activatePairedViewer(existing, {
          requestedPageId: parsed.page || null,
          initialAskDeepLink: parsed.ask ? parsed : null,
          mySession,
        });
        return;
      }
    }
  } catch {}
  if (mySession !== sessionGen) return;

  // Mode 3: Direct QR Scan / Pairing Link (`?p=sp2_...` or `#pair=sp2_...`)
  if (parsed.pair) {
    pendingPairCode = extractInviteCodeFromInput(parsed.pair);
    if (parsed.page) {
      pendingPostPairPageId = parsed.page;
    }
    if (isIPadOrIOS && !isStandalone) {
      // 1-scan handoff: keep `?p=...` in URL so iOS "Add to Home Screen" saves it and auto-pairs on open!
      setAppMode("pair");
      hideAllCardSubBoxes();
      iosGuideBox.hidden = false;
      iosStep2Text.textContent = "";
      appendInlineFormatted(
        iosStep2Text,
        "Open the **Syke** icon on your Home Screen — it pairs automatically with no second scan."
      );
      pairInSafariAnywayBtn.textContent = "Or pair temporarily in your browser";
      showCard({
        eyebrow: "One step left",
        dotState: "live",
        heading: "Add Syke to your Home Screen.",
        body: "Tap Share → Add to Home Screen, then open the Syke icon. Your pairing code comes with it automatically.",
      });
      return;
    }
    // Standalone Home Screen app or desktop: scrub `?p=...` / `#pair=...` and connect immediately.
    scrubPairingFromUrl();
    await executePairing(pendingPairCode);
    return;
  }

  // Mode 4: Unlinked `#page=<id>` Handoff
  if (parsed.page) {
    pendingPostPairPageId = parsed.page;
    setAppMode("handoff");
    hideAllCardSubBoxes();
    howPrivateDetails.hidden = false;
    if (!isMobileOrTabletDevice()) {
      showUnpairedControls({ pageId: parsed.page, openManualOnDesktop: true });
      showCard({
        eyebrow: "Private device link",
        dotState: "live",
        heading: "Open this page in Syke.",
        body: "This link carries no unlock key in the URL — only your paired devices can unlock it. Open it directly in Syke on this computer, or link this browser below.",
      });
      return;
    }
    showUnpairedControls({ pageId: parsed.page });
    showCard({
      eyebrow: "Private device link",
      dotState: "live",
      heading: "Open this page in your paired Syke viewer.",
      body: "This link carries no unlock key in the URL — only your paired devices can unlock it. Scan your machine's QR code to link this phone or tablet, or open the link in your installed Syke app.",
    });
    return;
  }

  // Mode 5: Unpaired Home — Desktop leads with local Syke handoff + inline browser linking;
  // iOS Safari gets 2-step Home Screen guide; Android & installed mobile PWAs get instant QR scan.
  setAppMode("home");
  hideAllCardSubBoxes();
  howPrivateDetails.hidden = false;
  if (!isMobileOrTabletDevice()) {
    showUnpairedControls({ pageId: null, openManualOnDesktop: true });
    showCard({
      eyebrow: "Private Reader",
      dotState: "live",
      heading: "Your pages, unlocked on your device.",
      body: "Open Syke locally on this computer, or link this browser to read your encrypted pages from anywhere.",
    });
    return;
  }
  if (isIPadOrIOS && !isStandalone) {
    pendingPairCode = null;
    iosGuideBox.hidden = false;
    iosStep2Text.textContent = "";
    appendInlineFormatted(
      iosStep2Text,
      "Open the **Syke** icon on your Home Screen and tap **Scan pairing QR**."
    );
    pairInSafariAnywayBtn.textContent = "Or scan QR in your browser temporarily";
    showCard({
      eyebrow: "Install on iOS",
      dotState: "live",
      heading: "Add Syke to your Home Screen.",
      body: "Save Syke once to your Home Screen, then point your camera at the pairing QR code on your machine.",
    });
    return;
  }

  showUnpairedControls({ pageId: null });
  showCard({
    eyebrow: "Private Reader",
    dotState: "live",
    heading: "Your pages, unlocked on your device.",
    body: "Open Pair device in Syke on your computer (or run syke peers pair --browser), then point your camera at the QR code.",
  });
}

boot();
