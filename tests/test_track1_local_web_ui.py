"""Track-1 Local Syke Web UI tests (Midnight Void, Pages, Ask, Graph, universal Pair device)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_HTML_PATH = REPO_ROOT / "syke" / "runtime" / "web" / "index.html"


def _read_web_html() -> str:
    return WEB_HTML_PATH.read_text(encoding="utf-8")


def _extract_single_script(html: str) -> str:
    matches = re.findall(r"<script\b[^>]*>([\s\S]*?)</script>", html, flags=re.IGNORECASE)
    assert len(matches) == 1, f"Expected exactly 1 <script> tag, found {len(matches)}"
    assert "<script>" in html, "Single <script> tag must have no attributes for test_web_ui.cjs"
    return matches[0]


def _extract_style(html: str) -> str:
    matches = re.findall(r"<style\b[^>]*>([\s\S]*?)</style>", html, flags=re.IGNORECASE)
    assert len(matches) == 1, f"Expected exactly 1 <style> tag, found {len(matches)}"
    return matches[0]


def _run_node_harness(js_body: str) -> dict[str, object]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node binary not available on PATH")
    proc = subprocess.run(
        [node, "-e", js_body],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"Node harness failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert lines, "Expected JSON output line from Node harness"
    return json.loads(lines[-1])


def test_existing_node_web_ui_and_memory_navigation_suites_pass() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node binary not available on PATH")
    proc = subprocess.run(
        [node, "--test", "tests/test_web_ui.cjs", "tests/test_memory_navigation.cjs"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Existing Node tests failed:\n{proc.stdout}\n{proc.stderr}"


def test_script_syntax_and_zero_external_cdns(tmp_path: Path) -> None:
    html = _read_web_html()
    script = _extract_single_script(html)

    assert not re.search(r"<script[^>]+src=", html, flags=re.IGNORECASE)
    assert not re.search(r'<link[^>]+href=["\']https?://', html, flags=re.IGNORECASE)

    node = shutil.which("node")
    if not node:
        pytest.skip("node binary not available on PATH")
    script_file = tmp_path / "local_web_ui.js"
    script_file.write_text(script, encoding="utf-8")
    check = subprocess.run([node, "--check", str(script_file)], capture_output=True, text=True)
    assert check.returncode == 0, check.stderr


def test_brand_tokens_and_zero_raw_hex_outside_theme_blocks() -> None:
    html = _read_web_html()
    css = _extract_style(html)

    # Midnight Void (dark default) tokens
    for token_snippet in (
        "--bg-primary: #050A14",
        "--bg-secondary: #0B1221",
        "--bg-panel: rgba(11, 18, 33, 0.94)",
        "--bg-elevated: #111A2E",
        "--bg-bar: rgba(5, 10, 20, 0.90)",
        "--text-primary: #F5F5F5",
        "--text-secondary: #94A3B8",
        "--text-muted: #64748B",
        "--accent-acid: #CCFF00",
        "--accent-acid-fg: #050A14",
        "--acid-text-glow: 0 0 10px rgba(204, 255, 0, 0.40)",
        "--status-ok: #CCFF00",
        "--status-err: #F87171",
        "--qr-canvas: #FFFFFF",
        '"Playfair Display"',
        '"JetBrains Mono"',
    ):
        assert token_snippet in css, f"Missing dark brand token: {token_snippet}"

    # Science-Book Day (light) tokens
    for token_snippet in (
        '[data-theme="light"]',
        "--bg-primary: #FBF8EF",
        "--bg-secondary: #FFFDF6",
        "--bg-elevated: #F3EDE0",
        "--text-primary: #1B2A4A",
        "--text-secondary: #4A5A78",
        "--text-muted: #6F7F9B",
        "--accent-acid: #2B4CC4",
        "--accent-acid-fg: #FFFDF6",
        "--acid-text-glow: none",
    ):
        assert token_snippet in css, f"Missing light brand token: {token_snippet}"

    # Reduced motion honored
    assert "@media (prefers-reduced-motion: reduce)" in css

    # Strip :root / [data-theme] token blocks and comments, then verify ZERO raw hex colors remain
    css_no_comments = re.sub(r"/\*[\s\S]*?\*/", "", css)
    css_without_theme_blocks = re.sub(
        r"(?::root(?:\[data-theme=[\"'](?:dark|light)[\"']\])?(?:\s*,\s*)?)+\s*\{[^}]*\}",
        "",
        css_no_comments,
    )
    stray_hexes = re.findall(r"#[0-9a-fA-F]{3,8}\b", css_without_theme_blocks)
    assert not stray_hexes, f"Raw hex found outside :root/[data-theme] blocks: {stray_hexes}"

    # Stop & destructive Remove buttons must stay neutral resting and hover to --status-err (never acid green)
    stop_match = re.search(r"\.btn-stop\s*\{([^}]*)\}", css)
    stop_hover = re.search(r"\.btn-stop:hover[^{]*\{([^}]*)\}", css)
    assert stop_match and "--accent-acid" not in stop_match.group(1)
    assert stop_hover and "--status-err" in stop_hover.group(1)

    danger_match = re.search(r"\.btn-danger-ghost\s*\{([^}]*)\}", css)
    danger_hover = re.search(r"\.btn-danger-ghost:hover[^{]*\{([^}]*)\}", css)
    assert danger_match is not None
    assert "--accent-acid" not in danger_match.group(1)
    assert "--border-strong" in danger_match.group(1)
    assert "--text-secondary" in danger_match.group(1)
    assert danger_hover is not None
    assert "--accent-acid" not in danger_hover.group(1)
    assert "--status-err" in danger_hover.group(1)
    assert "--status-err-tint" in danger_hover.group(1)

    row_remove_match = re.search(r"\.page-row-remove\s*\{([^}]*)\}", css)
    row_remove_hover = re.search(r"\.page-row-remove:hover[^{]*\{([^}]*)\}", css)
    assert row_remove_match and "--accent-acid" not in row_remove_match.group(1)
    assert row_remove_hover and "--status-err" in row_remove_hover.group(1)

    # Narrow-pane (<=600px split desktop browser & 375px phone) topbar overflow guard + wrapping Ask hint
    narrow_block = re.search(r"@media \(max-width: 600px\)\s*\{([\s\S]*?)\n  \}", css)
    assert narrow_block is not None, "Missing @media (max-width: 600px) responsive topbar rules"
    narrow_css = narrow_block.group(1)
    assert "display: flex;" in narrow_css
    assert "justify-content: space-between;" in narrow_css
    assert ".nav-tab" in narrow_css
    assert ".bar-right" in narrow_css
    assert ".pair-btn" in narrow_css
    assert ".pages-active-meta { display: none; }" in narrow_css

    hint_match = re.search(r"\.ask-composer-hint\s*\{([^}]*)\}", css)
    assert hint_match is not None
    assert "flex-wrap: wrap;" in hint_match.group(1)
    assert "gap: 6px;" in hint_match.group(1)


def test_security_copy_and_sandbox_contracts() -> None:
    html = _read_web_html()

    # Forbidden legacy & security strings
    for forbidden in (
        "iPhone",
        "iPad",
        "Scan QR on your Mac",
        "pair phone",
        "Pair your phone or tablet",
        "3-minute",
        "syke auth list",
        "allow-same-origin",
    ):
        assert forbidden.lower() not in html.lower(), f"Forbidden regression found: {forbidden!r}"

    # Required security & feature markers
    assert "X-Syke-Pair-Token" in html
    assert "syke setup auth" in html
    assert 'id="page-sandbox"' in html
    assert 'sandbox="allow-scripts"' in html
    assert 'referrerpolicy="no-referrer"' in html
    assert "/sandbox/frame.html" in html
    assert "syke-sandbox-ready" in html
    assert "syke-render" in html
    assert "syke-open-link" in html
    assert "/api/session" in html
    assert "/api/pages" in html
    assert 'id="pages-remove-btn"' in html
    assert "btn-danger-ghost" in html
    assert "/delete" in html
    assert "/api/peers" in html
    assert "/api/ask/start" in html
    assert "/api/ask/status" in html
    assert "/api/ask/cancel" in html
    assert "Pair device" in html
    assert "Another Syke" in html
    assert "Phone / tablet" in html
    assert "Other browser" in html
    assert "syke peers pair" in html

    # Verify new Pages / Ask / Pair sections never use .innerHTML
    script = _extract_single_script(html)
    for marker_start, marker_end in (
        ("// ─── Pages View", "// ─── Graph / Timeline API"),
        ("// ─── Universal Pair Device Modal", "// ─── Hash Navigation"),
    ):
        start_idx = script.index(marker_start)
        end_idx = script.index(marker_end)
        section_code = script[start_idx:end_idx]
        assert ".innerHTML" not in section_code, f"Found .innerHTML inside {marker_start}"


def test_council_escaping_and_md_codeblock_fixes_in_node() -> None:
    result = _run_node_harness(
        r"""
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync('syke/runtime/web/index.html', 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1].replace(/\bboot\(\);\s*$/, '');
const stubEl = () => ({
  innerHTML: '', textContent: '', style: {}, dataset: {}, value: '', hidden: false,
  classList: { add(){}, remove(){}, toggle(){}, contains(){ return false; } },
  childNodes: [], addEventListener(){}, querySelector(){ return null; }, querySelectorAll(){ return []; },
  setAttribute(){}, removeAttribute(){}, contains(){ return false; }, normalize(){}, focus(){},
  getContext(){ return { setTransform(){}, clearRect(){}, beginPath(){}, moveTo(){}, lineTo(){}, stroke(){}, fillText(){}, fillRect(){}, strokeRect(){} }; },
});
const els = new Map();
const getEl = k => { if (!els.has(k)) els.set(k, stubEl()); return els.get(k); };
const ctx = vm.createContext({
  window: { devicePixelRatio: 1, addEventListener(){}, matchMedia: () => ({ matches: false }) },
  document: { documentElement: getEl('html'), body: getEl('body'), querySelector: getEl, querySelectorAll: () => [], getElementById: id => getEl('#' + id) },
  localStorage: { getItem: () => null, setItem(){} },
  performance: { now: () => 1000 },
  AbortController,
  CSS: { escape: s => s },
  setTimeout: () => 1, clearTimeout(){}, setInterval(){}, clearInterval(){},
  requestAnimationFrame: () => 1,
  getComputedStyle: () => ({ getPropertyValue: () => '' }),
  fetch: async () => ({ ok: true, json: async () => ({}) }),
});
vm.runInContext(script, ctx);

const turnsHtml = vm.runInContext(
  `renderTurns([{ role: 'x" onclick="evil', blocks: [{ type: 'text', text: 'hi' }] }])`,
  ctx
);
const mdHtml = vm.runInContext(
  `mdToHtml("Before\\n\\n\`\`\`sh\\necho $$ $& $' $1\\n**not-bold** *not-em*\\n- not-a-list\\n\\n# not-heading\\n\`\`\`\\n\\nAfter **bold**")`,
  ctx
);
const nonceFromGetRandomValues = (() => {
  ctx.crypto = {
    getRandomValues(arr) {
      for (let i = 0; i < arr.length; i++) arr[i] = i + 1;
      return arr;
    },
  };
  return vm.runInContext(`makeNonce()`, ctx);
})();
console.log(JSON.stringify({ turnsHtml, mdHtml, nonceFromGetRandomValues }));
"""
    )
    turns_html = str(result["turnsHtml"])
    assert 'class="turn-role r-x&quot; onclick=&quot;evil"' in turns_html
    assert 'onclick="evil"' not in turns_html

    md_html = str(result["mdHtml"])
    assert "echo $$ $&amp; $&#39; $1" in md_html
    assert "**not-bold** *not-em*" in md_html
    assert "- not-a-list" in md_html
    assert "# not-heading" in md_html
    assert "<strong>not-bold</strong>" not in md_html
    assert "<em>not-em</em>" not in md_html
    assert "<li>not-a-list</li>" not in md_html
    assert "<h1>not-heading</h1>" not in md_html
    assert "<strong>bold</strong>" in md_html
    assert "\x00CB0\x00" not in md_html

    assert result["nonceFromGetRandomValues"] == "0102030405060708090a0b0c0d0e0f10"


def test_pages_sandbox_nonce_ask_and_universal_pair_flows_in_node() -> None:
    result = _run_node_harness(
        r"""
const fs = require('node:fs');
const vm = require('node:vm');

const html = fs.readFileSync('syke/runtime/web/index.html', 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1].replace(/\bboot\(\);\s*$/, '');

// Lightweight DOM matching browser semantics for createElement/appendChild/hidden/events
class MiniNode {
  constructor(tag, text = '') {
    this.tagName = tag.toUpperCase();
    this.nodeType = tag === '#text' ? 3 : 1;
    this.nodeValue = this.nodeType === 3 ? text : null;
    this.childNodes = [];
    this.parentNode = null;
    this.attributes = {};
    this.dataset = {};
    this.style = {};
    this.className = '';
    this.hidden = false;
    this.disabled = false;
    this.value = '';
    this.src = '';
    this.href = '';
    this.alt = '';
    this.content = '';
    this.scrollTop = 0;
    this.scrollHeight = 100;
    this.clientWidth = 900;
    this.clientHeight = 78;
    this._listeners = new Map();
    this.classList = {
      contains: n => this.className.split(/\s+/).includes(n),
      add: n => { this.className = [...new Set([...this.className.split(/\s+/).filter(Boolean), n])].join(' '); },
      remove: n => { this.className = this.className.split(/\s+/).filter(v => v !== n).join(' '); },
      toggle: (n, force) => {
        const on = force === undefined ? !this.classList.contains(n) : !!force;
        this.classList[on ? 'add' : 'remove'](n);
        return on;
      },
    };
  }
  get textContent() {
    return this.nodeType === 3 ? this.nodeValue : this.childNodes.map(c => c.textContent).join('');
  }
  set textContent(v) {
    this.childNodes.forEach(c => { c.parentNode = null; });
    this.childNodes = [];
    if (v !== '' && v != null) this.appendChild(new MiniNode('#text', String(v)));
  }
  appendChild(c) {
    c.parentNode = this;
    this.childNodes.push(c);
    return c;
  }
  setAttribute(k, v) {
    this.attributes[k] = String(v);
    if (k === 'id') this.id = String(v);
    if (k === 'class') this.className = String(v);
    if (k === 'hidden') this.hidden = true;
    if (k.startsWith('data-')) {
      this.dataset[k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase())] = String(v);
    }
  }
  removeAttribute(k) { delete this.attributes[k]; }
  addEventListener(type, fn) {
    const arr = this._listeners.get(type) || [];
    arr.push(fn);
    this._listeners.set(type, arr);
  }
  click() {
    for (const fn of this._listeners.get('click') || []) fn({ target: this, preventDefault(){}, stopPropagation(){} });
  }
  querySelectorAll(sel) {
    const out = [];
    const walk = n => {
      for (const c of n.childNodes) {
        if (c.nodeType === 1) {
          if (c._matches(sel)) out.push(c);
          walk(c);
        }
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  _matches(sel) {
    if (sel.startsWith('#')) return this.id === sel.slice(1);
    if (sel.startsWith('.')) return this.classList.contains(sel.slice(1));
    if (sel.startsWith('[') && sel.endsWith(']')) {
      const m = sel.match(/^\[([\w-]+)(?:="([^"]*)")?\]$/);
      if (!m) return false;
      const val = m[1].startsWith('data-')
        ? this.dataset[m[1].slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase())]
        : this.attributes[m[1]];
      return m[2] === undefined ? val !== undefined : val === m[2];
    }
    return this.tagName === sel.toUpperCase();
  }
  contains(node) { return this === node || this.childNodes.some(c => c.contains(node)); }
  normalize() {}
  focus() {}
}

const byId = new Map();
const getById = id => {
  if (!byId.has(id)) {
    const el = new MiniNode('div');
    el.id = id;
    byId.set(id, el);
  }
  return byId.get(id);
};

// Pre-register canvas + sandbox iframe + link-toast initial hidden state + pair tabs
const canvas = getById('timeline-canvas');
canvas.getContext = () => ({ setTransform(){}, clearRect(){}, beginPath(){}, moveTo(){}, lineTo(){}, stroke(){}, fillText(){}, fillRect(){}, strokeRect(){} });
getById('link-toast').hidden = true;
const sandboxPosted = [];
const sandbox = getById('page-sandbox');
sandbox.contentWindow = { postMessage(msg, target) { sandboxPosted.push({ msg, target }); } };

const pairTabs = ['syke', 'mobile', 'browser'].map(t => {
  const b = new MiniNode('button');
  b.className = 'pair-tab';
  b.dataset.pairTarget = t;
  return b;
});

const winListeners = new Map();
const historyCalls = [];
const windowObj = {
  devicePixelRatio: 1,
  innerWidth: 1280,
  location: { origin: 'http://127.0.0.1:4242', pathname: '/', search: '', hash: '#auth=boot_secret_123' },
  addEventListener(type, fn) {
    const arr = winListeners.get(type) || [];
    arr.push(fn);
    winListeners.set(type, arr);
  },
  matchMedia: () => ({ matches: false }),
};
const historyObj = {
  replaceState(_s, _t, url) {
    historyCalls.push(url);
    const idx = String(url).indexOf('#');
    windowObj.location.hash = idx >= 0 ? String(url).slice(idx) : '';
  },
};

const fetchCalls = [];
let pairStartMode = 'normal';
let askPollCount = 0;

async function fakeFetch(url, opts = {}) {
  const method = (opts.method || 'GET').toUpperCase();
  const headers = opts.headers || {};
  const credentials = opts.credentials || '';
  const body = opts.body ? JSON.parse(opts.body) : null;
  fetchCalls.push({ method, url, headers, credentials, body });

  if (url === '/api/session' && method === 'POST') {
    return { ok: true, status: 200, json: async () => ({ ok: true, pair_token: 'session_tok_xyz' }) };
  }
  if (url === '/api/pages') {
    return {
      ok: true, status: 200,
      json: async () => ({
        ok: true,
        pages: [{ id: 'abcdef123456', title: 'Architecture Note', source_machine: 'alpha', updated_at: 1766000000 }],
      }),
    };
  }
  if (url === '/api/pages/abcdef123456/content') {
    return {
      ok: true, status: 200,
      headers: { get: () => 'application/json' },
      json: async () => ({ ok: true, title: 'Architecture Note', source_machine: 'alpha', html: '<h1>Hello</h1>' }),
    };
  }
  if (url === '/api/peers') {
    return {
      ok: true, status: 200,
      json: async () => ({
        ok: true,
        this_machine: 'alpha',
        can_pair_devices: true,
        peers: [
          { name: 'beta', pubkey: 'aa'.repeat(32), can_ask: true, liveness: 'awake' },
          { name: 'Phone', pubkey: 'bb'.repeat(32), can_ask: false, liveness: 'asleep' },
        ],
      }),
    };
  }
  if (url === '/api/peers/ping' && method === 'POST') {
    return { ok: true, status: 200, json: async () => ({ ok: true, peers: [{ name: 'beta', pubkey_prefix: 'aa'.repeat(6), awake: true, rtt_ms: 9 }] }) };
  }
  if (url === '/api/ask/start' && method === 'POST') {
    return { ok: true, status: 200, json: async () => ({ ok: true, job_id: 'job-1', status_message: 'Searching…' }) };
  }
  if (url.startsWith('/api/ask/status')) {
    askPollCount += 1;
    if (askPollCount === 1) {
      return { ok: true, status: 200, json: async () => ({ status: 'working', status_message: 'Reading notes…', partial_text: 'Drafting…', elapsed_s: 3 }) };
    }
    return {
      ok: true, status: 200,
      json: async () => ({
        status: 'completed',
        answer: 'Safe <img src=x onerror=alert(1)> answer with #page=abcdef123456',
      }),
    };
  }
  if (url === '/api/ask/cancel' && method === 'POST') {
    return { ok: true, status: 200, json: async () => ({ ok: true }) };
  }
  if (url === '/api/pair/start' && method === 'POST') {
    if (pairStartMode === 'locked') {
      return { ok: false, status: 401, json: async () => ({ ok: false, unlock_hint: 'Run syke setup web --open to unlock on this browser.' }) };
    }
    const target = body && body.target;
    return {
      ok: true, status: 200,
      json: async () => ({
        ok: true,
        session_id: 'sid-' + target,
        target,
        viewer_url: 'https://view.mysyke.com',
        invite_code: 'sp2_testcode',
        browser_pair_url: 'https://view.mysyke.com/#pair=sp2_testcode',
        join_command: 'syke peers join sp2_testcode --no-admin',
        agent_instruction: 'Run syke peers join sp2_testcode --no-admin and report the safety code.',
        qr_data_uri: 'data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=',
      }),
    };
  }
  if (url.startsWith('/api/pair/status')) {
    return {
      ok: true, status: 200,
      json: async () => ({ ok: true, state: 'confirm', device_name: 'Mac Studio', device_os: 'macOS', safety_code: '482-913' }),
    };
  }
  if (url === '/api/pair/decision' || url === '/api/pair/cancel') {
    return { ok: true, status: 200, json: async () => ({ ok: true }) };
  }
  return { ok: true, status: 200, json: async () => ({}) };
}

const documentObj = {
  documentElement: new MiniNode('html'),
  body: new MiniNode('body'),
  createElement: tag => new MiniNode(tag),
  createTextNode: txt => new MiniNode('#text', txt),
  createDocumentFragment: () => new MiniNode('#fragment'),
  getElementById: id => getById(id),
  querySelector: sel => {
    if (sel.startsWith('#')) return getById(sel.slice(1));
    if (sel === 'meta[name="syke-pair-token"]') return null;
    return null;
  },
  querySelectorAll: sel => {
    if (sel === '.pair-tab') return pairTabs;
    return [];
  },
};

const ctx = vm.createContext({
  window: windowObj,
  document: documentObj,
  history: historyObj,
  crypto: { randomUUID: () => 'nonce-fixed-001' },
  localStorage: { getItem: () => null, setItem(){} },
  performance: { now: () => 1000 },
  AbortController,
  CSS: { escape: s => s },
  setTimeout: () => 1, clearTimeout(){}, setInterval: () => 1, clearInterval(){},
  requestAnimationFrame: () => 1,
  getComputedStyle: () => ({ getPropertyValue: () => '' }),
  fetch: fakeFetch,
});
vm.runInContext(script, ctx);

(async () => {
  // 1. #auth= session unlock + URL scrub
  await vm.runInContext('bootstrapSessionFromHash()', ctx);
  const sessionToken = vm.runInContext('S.sessionPairToken', ctx);
  const scrubbedHash = windowObj.location.hash;

  // 2. Pages load + sandbox nonce handshake (wrong nonce ignored, right nonce renders)
  await vm.runInContext('loadPages({ openId: "abcdef123456" })', ctx);
  const sandboxSrc = sandbox.src;
  const msgListeners = winListeners.get('message') || [];
  for (const fn of msgListeners) fn({ source: sandbox.contentWindow, data: { type: 'syke-sandbox-ready', nonce: 'WRONG' } });
  const postedAfterWrong = sandboxPosted.length;
  for (const fn of msgListeners) fn({ source: sandbox.contentWindow, data: { type: 'syke-sandbox-ready', nonce: 'nonce-fixed-001' } });
  const postedAfterRight = sandboxPosted.length;
  const renderedPayload = sandboxPosted[0] ? sandboxPosted[0].msg : null;

  // External link toast allows https and rejects javascript:
  for (const fn of msgListeners) fn({ source: sandbox.contentWindow, data: { type: 'syke-open-link', href: 'javascript:alert(1)' } });
  const toastAfterJs = getById('link-toast').hidden;
  for (const fn of msgListeners) fn({ source: sandbox.contentWindow, data: { type: 'syke-open-link', href: 'https://mysyke.com' } });
  const toastHref = getById('link-toast-href').href;
  const toastAfterHttps = getById('link-toast').hidden;

  // 3. Ask view: peers switcher + remote peer target + poll + safe DOM rendering + clickable #page= card
  await vm.runInContext('loadPeers()', ctx);
  const machineNameLoaded = vm.runInContext('S.machineName', ctx);
  const targetBarVisibleWithPeer = !getById('ask-target-bar').hidden;
  const peerPillCount = getById('ask-peer-pills').childNodes.length;
  // Select remote peer pill ("beta") and submit
  vm.runInContext('S.askTarget = "beta"', ctx);
  await vm.runInContext('submitAsk("Where is the architecture note?")', ctx);
  const askStartCall = fetchCalls.find(c => c.url === '/api/ask/start');
  await vm.runInContext('pollAskStatus("job-1", S.askActiveMsgId)', ctx);
  const partialRendered = getById('ask-thread').textContent.includes('Drafting…');
  await vm.runInContext('pollAskStatus("job-1", S.askActiveMsgId)', ctx);
  const finalThreadText = getById('ask-thread').textContent;
  const imgNodesInAsk = getById('ask-thread').querySelectorAll('img').length;
  const pageCards = getById('ask-thread').querySelectorAll('.ask-page-card');
  const pageCardsInAsk = pageCards.length;
  // Click the #page= card -> must switch to Pages section and open that page!
  vm.runInContext('S.section = "ask"; S.activePageId = null;', ctx);
  pageCards[0].click();
  await new Promise(resolve => setImmediate(resolve));
  const sectionAfterCardClick = vm.runInContext('S.section', ctx);
  const activePageAfterCardClick = vm.runInContext('S.activePageId', ctx);

  // Single-machine mode hides target switcher
  vm.runInContext('S.peers = [{ name: "Phone", can_ask: false, kind: "viewer" }]; renderAskPeers()', ctx);
  const targetBarHiddenSingleMachine = getById('ask-target-bar').hidden;

  // 4. Universal Pair device modal across all 3 targets + SAS confirm + 401 unlock hint
  await vm.runInContext('startPairSession("syke")', ctx);
  const sykeText = getById('pair-body').textContent;
  await vm.runInContext('startPairSession("mobile")', ctx);
  const mobileQrCount = getById('pair-body').querySelectorAll('img').length;
  await vm.runInContext('startPairSession("browser")', ctx);
  const browserText = getById('pair-body').textContent;
  const browserQrCount = getById('pair-body').querySelectorAll('img').length;
  await vm.runInContext('pollPairStatus()', ctx);
  const sasCode = getById('pair-sas').textContent;
  const approveLabelBrowser = getById('pair-approve-btn').textContent;
  pairStartMode = 'locked';
  await vm.runInContext('startPairSession("syke")', ctx);
  const unlockText = getById('pair-unlock-box').textContent;

  const sessionCall = fetchCalls.find(c => c.url === '/api/session');
  const pairStartCalls = fetchCalls.filter(c => c.url === '/api/pair/start');
  const pairTargets = pairStartCalls.map(c => c.body && c.body.target);
  const pairHeaderTokens = pairStartCalls.map(c => c.headers && c.headers['X-Syke-Pair-Token']);
  const pairCredentials = pairStartCalls.map(c => c.credentials);

  console.log(JSON.stringify({
    sessionToken,
    sessionCredentials: sessionCall && sessionCall.credentials,
    machineNameLoaded,
    askStartTarget: askStartCall && askStartCall.body && askStartCall.body.target,
    scrubbedHash,
    historyCalls,
    sandboxSrc,
    postedAfterWrong,
    postedAfterRight,
    renderedPayload,
    toastAfterJs,
    toastAfterHttps,
    toastHref,
    targetBarVisibleWithPeer,
    peerPillCount,
    partialRendered,
    finalThreadText,
    imgNodesInAsk,
    pageCardsInAsk,
    sectionAfterCardClick,
    activePageAfterCardClick,
    targetBarHiddenSingleMachine,
    sykeText,
    mobileQrCount,
    browserText,
    browserQrCount,
    sasCode,
    approveLabelBrowser,
    unlockText,
    pairTargets,
    pairHeaderTokens,
    pairCredentials,
  }));
})().catch(err => { console.error(err); process.exit(1); });
"""
    )

    # 1. Session bootstrap (same-origin cookie + scrubbed #auth= to "/", then clicking #page= card)
    assert result["sessionToken"] == "session_tok_xyz"
    assert result["sessionCredentials"] == "same-origin"
    assert result["machineNameLoaded"] == "alpha"
    assert result["askStartTarget"] == "beta"
    assert result["scrubbedHash"] == ""
    assert result["historyCalls"] == ["/", "/#page=abcdef123456"]

    # 2. Sealed sandbox handshake
    assert str(result["sandboxSrc"]).startswith("/sandbox/frame.html?r=")
    assert "n=nonce-fixed-001" in str(result["sandboxSrc"])
    assert result["postedAfterWrong"] == 0
    assert result["postedAfterRight"] == 1
    assert result["renderedPayload"] == {
        "type": "syke-render",
        "html": "<h1>Hello</h1>",
        "nonce": "nonce-fixed-001",
    }
    assert result["toastAfterJs"] is True
    assert result["toastAfterHttps"] is False
    assert result["toastHref"] == "https://mysyke.com"

    # 3. Ask flow
    assert result["targetBarVisibleWithPeer"] is True
    assert result["peerPillCount"] == 2  # This computer + beta (Phone viewer excluded)
    assert result["partialRendered"] is True
    assert "<img src=x onerror=alert(1)>" in str(result["finalThreadText"])
    assert result["imgNodesInAsk"] == 0  # Zero XSS / zero innerHTML!
    assert result["pageCardsInAsk"] == 1
    assert result["sectionAfterCardClick"] == "pages"
    assert result["activePageAfterCardClick"] == "abcdef123456"
    assert result["targetBarHiddenSingleMachine"] is True

    # 4. Universal Pair device modal
    assert "syke peers join sp2_testcode --no-admin" in str(result["sykeText"])
    assert "syke peers pair" in str(result["sykeText"])
    assert result["mobileQrCount"] == 1
    assert "https://view.mysyke.com/#pair=sp2_testcode" in str(result["browserText"])
    assert "sp2_testcode" in str(result["browserText"])
    assert result["browserQrCount"] == 0  # Zero webcam QR on Other browser tab!
    assert result["sasCode"] == "482-913"
    assert result["approveLabelBrowser"] == "Approve browser"
    assert "Run syke setup web --open to unlock on this browser." in str(result["unlockText"])
    assert result["pairTargets"] == ["syke", "mobile", "browser", "syke"]
    assert all(tok == "session_tok_xyz" for tok in result["pairHeaderTokens"])  # type: ignore[union-attr]
    assert all(c == "same-origin" for c in result["pairCredentials"])  # type: ignore[union-attr]


def test_session_hydration_hashchange_401_boot_dedupe_ask_and_dynamic_pair_in_node() -> None:
    """Verify final-polish fixes: GET /api/session hydration, hashchange #auth=, 401 unlock cards,
    deduped boot() fetches, double-Enter Ask guard, queued status, pingPeers pubkey_prefix + rtt
    clear, dynamic viewer_url, and can_pair_devices=false."""
    result = _run_node_harness(
        r"""
const fs = require('node:fs');
const vm = require('node:vm');

const html = fs.readFileSync('syke/runtime/web/index.html', 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1].replace(/\bboot\(\);\s*$/, '');

class MiniNode {
  constructor(tag, text = '') {
    this.tagName = tag.toUpperCase();
    this.nodeType = tag === '#text' ? 3 : 1;
    this.nodeValue = this.nodeType === 3 ? text : null;
    this.childNodes = [];
    this.parentNode = null;
    this.attributes = {};
    this.dataset = {};
    this.style = {};
    this.className = '';
    this.hidden = false;
    this.disabled = false;
    this.title = '';
    this.value = '';
    this.src = '';
    this.href = '';
    this.alt = '';
    this.content = '';
    this.scrollTop = 0;
    this.scrollHeight = 100;
    this.clientWidth = 900;
    this.clientHeight = 78;
    this._listeners = new Map();
    this.classList = {
      contains: n => this.className.split(/\s+/).includes(n),
      add: n => { this.className = [...new Set([...this.className.split(/\s+/).filter(Boolean), n])].join(' '); },
      remove: n => { this.className = this.className.split(/\s+/).filter(v => v !== n).join(' '); },
      toggle: (n, force) => {
        const on = force === undefined ? !this.classList.contains(n) : !!force;
        this.classList[on ? 'add' : 'remove'](n);
        return on;
      },
    };
  }
  get textContent() {
    return this.nodeType === 3 ? this.nodeValue : this.childNodes.map(c => c.textContent).join('');
  }
  set textContent(v) {
    this.childNodes.forEach(c => { c.parentNode = null; });
    this.childNodes = [];
    if (v !== '' && v != null) this.appendChild(new MiniNode('#text', String(v)));
  }
  appendChild(c) {
    c.parentNode = this;
    this.childNodes.push(c);
    return c;
  }
  setAttribute(k, v) {
    this.attributes[k] = String(v);
    if (k === 'id') this.id = String(v);
    if (k === 'class') this.className = String(v);
    if (k === 'hidden') this.hidden = true;
    if (k.startsWith('data-')) {
      this.dataset[k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase())] = String(v);
    }
  }
  removeAttribute(k) { delete this.attributes[k]; }
  addEventListener(type, fn) {
    const arr = this._listeners.get(type) || [];
    arr.push(fn);
    this._listeners.set(type, arr);
  }
  querySelectorAll(sel) {
    const out = [];
    const walk = n => {
      for (const c of n.childNodes) {
        if (c.nodeType === 1) {
          if (c._matches(sel)) out.push(c);
          walk(c);
        }
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  _matches(sel) {
    if (sel.startsWith('#')) return this.id === sel.slice(1);
    if (sel.startsWith('.')) return this.classList.contains(sel.slice(1));
    return this.tagName === sel.toUpperCase();
  }
  contains(node) { return this === node || this.childNodes.some(c => c.contains(node)); }
  normalize() {}
  focus() {}
}

function makeEnv(initialHash, fetchImpl) {
  const byId = new Map();
  const getById = id => {
    if (!byId.has(id)) {
      const el = new MiniNode('div');
      el.id = id;
      byId.set(id, el);
    }
    return byId.get(id);
  };
  const canvas = getById('timeline-canvas');
  canvas.getContext = () => ({ setTransform(){}, clearRect(){}, beginPath(){}, moveTo(){}, lineTo(){}, stroke(){}, fillText(){}, fillRect(){}, strokeRect(){} });
  const sandbox = getById('page-sandbox');
  sandbox.contentWindow = { postMessage(){} };

  const winListeners = new Map();
  const historyCalls = [];
  const windowObj = {
    devicePixelRatio: 1,
    innerWidth: 1280,
    location: { origin: 'http://127.0.0.1:8765', pathname: '/', search: '', hash: initialHash },
    addEventListener(type, fn) {
      const arr = winListeners.get(type) || [];
      arr.push(fn);
      winListeners.set(type, arr);
    },
    matchMedia: () => ({ matches: false }),
  };
  const historyObj = {
    replaceState(_s, _t, url) {
      historyCalls.push(url);
      const idx = String(url).indexOf('#');
      windowObj.location.hash = idx >= 0 ? String(url).slice(idx) : '';
    },
  };
  const documentObj = {
    documentElement: new MiniNode('html'),
    body: new MiniNode('body'),
    createElement: tag => new MiniNode(tag),
    createTextNode: txt => new MiniNode('#text', txt),
    createDocumentFragment: () => new MiniNode('#fragment'),
    getElementById: id => getById(id),
    querySelector: sel => (sel.startsWith('#') ? getById(sel.slice(1)) : null),
    querySelectorAll: () => [],
  };
  const ctx = vm.createContext({
    window: windowObj,
    document: documentObj,
    history: historyObj,
    URL,
    crypto: { randomUUID: () => 'nonce-polish-001' },
    localStorage: { getItem: () => null, setItem(){} },
    performance: { now: () => 1000 },
    AbortController,
    CSS: { escape: s => s },
    setTimeout: () => 1, clearTimeout(){}, setInterval: () => 1, clearInterval(){},
    requestAnimationFrame: () => 1,
    getComputedStyle: () => ({ getPropertyValue: () => '' }),
    fetch: fetchImpl,
  });
  vm.runInContext(script, ctx);
  return { ctx, getById, windowObj, winListeners, historyCalls };
}

(async () => {
  // Scenario A: GET /api/session hydration on boot + deduped default "/" boot (no hash rewrite)
  const callsA = [];
  const envA = makeEnv('', async (url, opts = {}) => {
    const method = (opts.method || 'GET').toUpperCase();
    callsA.push({ method, url, credentials: opts.credentials || '' });
    if (url === '/api/session' && method === 'GET') {
      return { ok: true, status: 200, json: async () => ({ ok: true, authenticated: true, pair_token: 'hydrated_cookie_tok' }) };
    }
    if (url === '/api/health') return { ok: true, status: 200, json: async () => ({ db_present: true }) };
    if (url === '/api/pages') {
      return { ok: true, status: 200, json: async () => ({ ok: true, pages: [{ id: 'doc.v1', title: 'Doc V1', source_machine: 'alpha' }] }) };
    }
    if (url === '/api/pages/doc.v1/content') {
      return { ok: true, status: 200, headers: { get: () => 'application/json' }, json: async () => ({ ok: true, html: '<p>ok</p>' }) };
    }
    if (url === '/api/peers') return { ok: true, status: 200, json: async () => ({ ok: true, this_machine: 'alpha', can_pair_devices: true, peers: [] }) };
    if (url === '/api/current-graph') return { ok: true, status: 200, json: async () => ({ db_present: true, memories: [], links: [] }) };
    if (url.startsWith('/api/timeline')) return { ok: true, status: 200, json: async () => ({ events: [], window: { start: '2026-12-10T00:00:00Z', end: '2026-12-17T00:00:00Z' } }) };
    return { ok: true, status: 200, json: async () => ({}) };
  });
  await vm.runInContext('boot()', envA.ctx);
  const hydratedToken = vm.runInContext('S.sessionPairToken', envA.ctx);
  const defaultBootPagesCount = callsA.filter(c => c.url === '/api/pages').length;
  const defaultBootContentCount = callsA.filter(c => c.url === '/api/pages/doc.v1/content').length;
  const defaultBootHistory = envA.historyCalls.slice();

  // Scenario B: boot() with #page= fetches /api/pages ONCE and /content ONCE
  const callsB = [];
  const envB = makeEnv('#page=doc.v1', async (url, opts = {}) => {
    const method = (opts.method || 'GET').toUpperCase();
    callsB.push({ method, url });
    if (url === '/api/session' && method === 'GET') {
      return { ok: true, status: 200, json: async () => ({ ok: true, authenticated: true, pair_token: 'tok_b' }) };
    }
    if (url === '/api/health') return { ok: true, status: 200, json: async () => ({ db_present: true }) };
    if (url === '/api/pages') {
      return { ok: true, status: 200, json: async () => ({ ok: true, pages: [{ id: 'doc.v1', title: 'Doc V1', source_machine: 'alpha' }] }) };
    }
    if (url === '/api/pages/doc.v1/content') {
      return { ok: true, status: 200, headers: { get: () => 'application/json' }, json: async () => ({ ok: true, html: '<p>ok</p>' }) };
    }
    if (url === '/api/peers') return { ok: true, status: 200, json: async () => ({ ok: true, this_machine: 'alpha', can_pair_devices: true, peers: [] }) };
    if (url === '/api/current-graph') return { ok: true, status: 200, json: async () => ({ db_present: true, memories: [], links: [] }) };
    if (url.startsWith('/api/timeline')) return { ok: true, status: 200, json: async () => ({ events: [], window: { start: '2026-12-10T00:00:00Z', end: '2026-12-17T00:00:00Z' } }) };
    return { ok: true, status: 200, json: async () => ({}) };
  });
  await vm.runInContext('boot()', envB.ctx);
  const deepLinkPagesCount = callsB.filter(c => c.url === '/api/pages').length;
  const deepLinkContentCount = callsB.filter(c => c.url === '/api/pages/doc.v1/content').length;

  // Scenario C: 401 unlock cards on /api/pages, /api/pages/<id>/content, /api/peers + hashchange #auth= unlock
  let locked = true;
  const callsC = [];
  const envC = makeEnv('', async (url, opts = {}) => {
    const method = (opts.method || 'GET').toUpperCase();
    callsC.push({ method, url });
    if (url === '/api/session' && method === 'GET') {
      return { ok: true, status: 200, json: async () => ({ ok: true, authenticated: !locked }) };
    }
    if (url === '/api/session' && method === 'POST') {
      locked = false;
      return { ok: true, status: 200, json: async () => ({ ok: true, pair_token: 'hashchange_tok' }) };
    }
    if (url === '/api/pages') {
      if (locked) {
        return { ok: false, status: 401, json: async () => ({ ok: false, unlock_hint: 'Run syke setup web --open to unlock on this browser.' }) };
      }
      return { ok: true, status: 200, json: async () => ({ ok: true, pages: [{ id: 'abcdef123456', title: 'Unlocked Page', source_machine: 'alpha' }] }) };
    }
    if (url === '/api/pages/abcdef123456/content') {
      if (locked) {
        return { ok: false, status: 401, json: async () => ({ ok: false, unlock_hint: 'Run syke setup web --open to unlock on this browser.' }) };
      }
      return { ok: true, status: 200, headers: { get: () => 'application/json' }, json: async () => ({ ok: true, title: 'Unlocked Page', html: '<p>unlocked</p>' }) };
    }
    if (url === '/api/peers') {
      if (locked) {
        return { ok: false, status: 401, json: async () => ({ ok: false, unlock_hint: 'Run syke setup web --open to unlock on this browser.' }) };
      }
      return {
        ok: true, status: 200,
        json: async () => ({
          ok: true,
          this_machine: 'alpha',
          can_pair_devices: true,
          peers: [{ name: 'beta', pubkey: '112233445566' + '00'.repeat(26), can_ask: true, liveness: 'awake', rtt_ms: 14 }],
        }),
      };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  });
  await vm.runInContext('loadPages()', envC.ctx);
  const pages401Card = envC.getById('pages-state-card').textContent;
  await vm.runInContext('openPage("abcdef123456", { updateHash: false })', envC.ctx);
  const content401Card = envC.getById('pages-state-card').textContent;
  await vm.runInContext('loadPeers()', envC.ctx);
  const peers401Card = envC.getById('ask-thread').textContent;

  // Trigger hashchange with #auth= + #page=
  envC.windowObj.location.hash = '#auth=live_unlock_secret&page=abcdef123456';
  for (const fn of envC.winListeners.get('hashchange') || []) {
    await fn();
  }
  const tokenAfterHashchange = vm.runInContext('S.sessionPairToken', envC.ctx);
  const hashAfterHashchange = envC.windowObj.location.hash;
  const activePageAfterHashchange = vm.runInContext('S.activePageId', envC.ctx);

  // Scenario D: Double-Enter Ask guard + queued status + pingPeers pubkey_prefix & stale rtt clear + dynamic viewer_url + can_pair_devices=false
  let resolveAskStart;
  let askStartCount = 0;
  let pingRound = 0;
  let pairStartCount = 0;
  const envD = makeEnv('', async (url, opts = {}) => {
    const method = (opts.method || 'GET').toUpperCase();
    const body = opts.body ? JSON.parse(opts.body) : null;
    if (url === '/api/peers') {
      return {
        ok: true, status: 200,
        json: async () => ({
          ok: true,
          this_machine: 'alpha',
          can_pair_devices: true,
          peers: [{ name: 'beta', pubkey: 'abcdef012345' + '99'.repeat(26), can_ask: true, liveness: 'awake', rtt_ms: 42 }],
        }),
      };
    }
    if (url === '/api/peers/ping' && method === 'POST') {
      pingRound += 1;
      if (pingRound === 1) {
        return { ok: true, status: 200, json: async () => ({ ok: true, peers: [{ pubkey_prefix: 'abcdef012345', awake: true, rtt_ms: 17 }] }) };
      }
      return { ok: true, status: 200, json: async () => ({ ok: true, peers: [{ pubkey_prefix: 'abcdef012345', awake: false, rtt_ms: null }] }) };
    }
    if (url === '/api/ask/start' && method === 'POST') {
      askStartCount += 1;
      return await new Promise(resolve => {
        resolveAskStart = () => resolve({ ok: true, status: 200, json: async () => ({ ok: true, job_id: 'remote-job-1', target_name: 'beta', status: 'queued' }) });
      });
    }
    if (url.startsWith('/api/ask/status')) {
      return { ok: true, status: 200, json: async () => ({ ok: true, status: 'queued', target_name: 'beta' }) };
    }
    if (url === '/api/pair/start' && method === 'POST') {
      pairStartCount += 1;
      const target = body && body.target;
      return {
        ok: true, status: 200,
        json: async () => ({
          ok: true,
          session_id: 'sid-dyn-' + target,
          target,
          viewer_url: 'https://viewer.custom.test',
          invite_code: 'sp2_custom',
          browser_pair_url: 'https://viewer.custom.test/#pair=sp2_custom',
          qr_data_uri: 'data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=',
        }),
      };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  });

  await vm.runInContext('loadPeers()', envD.ctx);
  await vm.runInContext('pingPeers()', envD.ctx);
  const rttAfterAwakePing = vm.runInContext('S.peers[0].rtt_ms', envD.ctx);
  await vm.runInContext('pingPeers()', envD.ctx);
  const rttAfterAsleepPing = vm.runInContext('S.peers[0].rtt_ms', envD.ctx);
  const awakeAfterAsleepPing = vm.runInContext('S.peers[0].awake', envD.ctx);

  // Double-Enter race: second submitAsk while first /api/ask/start is still pending MUST be ignored
  vm.runInContext('S.askTarget = "beta"', envD.ctx);
  const p1 = vm.runInContext('submitAsk("First question")', envD.ctx);
  const p2 = vm.runInContext('submitAsk("Duplicate enter")', envD.ctx);
  resolveAskStart();
  await Promise.all([p1, p2]);
  await vm.runInContext('pollAskStatus("remote-job-1", S.askActiveMsgId)', envD.ctx);
  const queuedStatusText = envD.getById('ask-thread').textContent;

  // Dynamic viewer_url in mobile & browser pair tabs
  await vm.runInContext('startPairSession("mobile")', envD.ctx);
  const mobileDynamicText = envD.getById('pair-body').textContent;
  const mobileDynamicSubtitle = envD.getById('pair-subtitle').textContent;
  await vm.runInContext('startPairSession("browser")', envD.ctx);
  const browserDynamicText = envD.getById('pair-body').textContent;

  // can_pair_devices === false disables pairing cleanly with calm modal explanation & zero /api/pair/start POST
  const pairStartBeforeNonAdmin = pairStartCount;
  vm.runInContext('S.canPairDevices = false; updatePairDeviceButtonState(); openPairModal("syke");', envD.ctx);
  const pairBtnMuted = envD.getById('pair-device-btn').classList.contains('pair-btn-muted');
  const pairNonAdminTitle = envD.getById('pair-title').textContent;
  const pairNonAdminBody = envD.getById('pair-body').textContent;
  const pairStartAfterNonAdmin = pairStartCount;

  console.log(JSON.stringify({
    hydratedToken,
    defaultBootPagesCount,
    defaultBootContentCount,
    defaultBootHistory,
    deepLinkPagesCount,
    deepLinkContentCount,
    pages401Card,
    content401Card,
    peers401Card,
    tokenAfterHashchange,
    hashAfterHashchange,
    activePageAfterHashchange,
    rttAfterAwakePing,
    rttAfterAsleepPing: rttAfterAsleepPing === undefined ? null : rttAfterAsleepPing,
    awakeAfterAsleepPing,
    askStartCount,
    queuedStatusText,
    mobileDynamicText,
    mobileDynamicSubtitle,
    browserDynamicText,
    pairBtnMuted,
    pairNonAdminTitle,
    pairNonAdminBody,
    pairStartSkippedNonAdmin: pairStartAfterNonAdmin === pairStartBeforeNonAdmin,
  }));
})().catch(err => { console.error(err); process.exit(1); });
"""
    )

    # GET /api/session hydration + deduped default "/" boot without hash mutation
    assert result["hydratedToken"] == "hydrated_cookie_tok"
    assert result["defaultBootPagesCount"] == 1
    assert result["defaultBootContentCount"] == 1
    assert result["defaultBootHistory"] == []

    # Deduped #page= deep-link boot
    assert result["deepLinkPagesCount"] == 1
    assert result["deepLinkContentCount"] == 1

    # Calm 401 unlock notice cards across pages, page content, and peers
    expected_hint = "Run syke setup web --open to unlock on this browser."
    assert expected_hint in str(result["pages401Card"])
    assert expected_hint in str(result["content401Card"])
    assert expected_hint in str(result["peers401Card"])

    # hashchange #auth= unlocks, scrubs secret, and opens page
    assert result["tokenAfterHashchange"] == "hashchange_tok"
    assert result["hashAfterHashchange"] == "#page=abcdef123456"
    assert result["activePageAfterHashchange"] == "abcdef123456"

    # pingPeers pubkey_prefix matching + stale rtt_ms cleared on asleep
    assert result["rttAfterAwakePing"] == 17
    assert result["rttAfterAsleepPing"] is None
    assert result["awakeAfterAsleepPing"] is False

    # Double-Enter Ask guard + calm queued status message
    assert result["askStartCount"] == 1
    assert "Queued for beta — waiting for wake…" in str(result["queuedStatusText"])

    # Dynamic viewer_url & neutral iOS/Android step 1 copy
    assert (
        "1. Point your phone or tablet camera at this code (or open viewer.custom.test "
        "and install the app / Add to Home Screen)."
    ) in str(result["mobileDynamicText"])
    assert "viewer.custom.test" in str(result["mobileDynamicSubtitle"])
    assert "viewer.custom.test" in str(result["browserDynamicText"])
    assert "view.mysyke.com" not in str(result["mobileDynamicText"])

    # can_pair_devices === false calm non-admin modal & zero surprise 403 POST
    assert result["pairBtnMuted"] is True
    assert "admin" in str(result["pairNonAdminTitle"]).lower()
    assert "syke peers pair" in str(result["pairNonAdminBody"])
    assert result["pairStartSkippedNonAdmin"] is True


def test_pages_remove_flow_in_node() -> None:
    """Verify calm Remove UI: confirm copy, sidebar × stopPropagation, POST /delete,
    advancing to next page, blanking sandbox + clearing #page= hash when empty, and 401 handling."""
    result = _run_node_harness(
        r"""
const fs = require('node:fs');
const vm = require('node:vm');

const html = fs.readFileSync('syke/runtime/web/index.html', 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1].replace(/\bboot\(\);\s*$/, '');

class MiniNode {
  constructor(tag, text = '') {
    this.tagName = tag.toUpperCase();
    this.nodeType = tag === '#text' ? 3 : 1;
    this.nodeValue = this.nodeType === 3 ? text : null;
    this.childNodes = [];
    this.parentNode = null;
    this.attributes = {};
    this.dataset = {};
    this.style = {};
    this.className = '';
    this.hidden = false;
    this.disabled = false;
    this.title = '';
    this.value = '';
    this.src = '';
    this.href = '';
    this.content = '';
    this._listeners = new Map();
    this.classList = {
      contains: n => this.className.split(/\s+/).includes(n),
      add: n => { this.className = [...new Set([...this.className.split(/\s+/).filter(Boolean), n])].join(' '); },
      remove: n => { this.className = this.className.split(/\s+/).filter(v => v !== n).join(' '); },
      toggle: (n, force) => {
        const on = force === undefined ? !this.classList.contains(n) : !!force;
        this.classList[on ? 'add' : 'remove'](n);
        return on;
      },
    };
  }
  get textContent() {
    return this.nodeType === 3 ? this.nodeValue : this.childNodes.map(c => c.textContent).join('');
  }
  set textContent(v) {
    this.childNodes.forEach(c => { c.parentNode = null; });
    this.childNodes = [];
    if (v !== '' && v != null) this.appendChild(new MiniNode('#text', String(v)));
  }
  appendChild(c) {
    c.parentNode = this;
    this.childNodes.push(c);
    return c;
  }
  setAttribute(k, v) {
    this.attributes[k] = String(v);
    if (k === 'id') this.id = String(v);
    if (k === 'class') this.className = String(v);
    if (k === 'hidden') this.hidden = true;
    if (k.startsWith('data-')) {
      this.dataset[k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase())] = String(v);
    }
  }
  removeAttribute(k) { delete this.attributes[k]; }
  addEventListener(type, fn) {
    const arr = this._listeners.get(type) || [];
    arr.push(fn);
    this._listeners.set(type, arr);
  }
  click() {
    let stopped = false;
    const ev = {
      target: this,
      preventDefault() {},
      stopPropagation() { stopped = true; },
    };
    let cur = this;
    while (cur) {
      for (const fn of cur._listeners.get('click') || []) fn(ev);
      if (stopped) break;
      cur = cur.parentNode;
    }
  }
  querySelectorAll(sel) {
    const out = [];
    const walk = n => {
      for (const c of n.childNodes) {
        if (c.nodeType === 1) {
          if (c._matches(sel)) out.push(c);
          walk(c);
        }
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  _matches(sel) {
    if (sel.startsWith('#')) return this.id === sel.slice(1);
    if (sel.startsWith('.')) return this.classList.contains(sel.slice(1));
    return this.tagName === sel.toUpperCase();
  }
  contains(node) { return this === node || this.childNodes.some(c => c.contains(node)); }
  normalize() {}
  focus() {}
}

const byId = new Map();
const getById = id => {
  if (!byId.has(id)) {
    const el = new MiniNode('div');
    el.id = id;
    byId.set(id, el);
  }
  return byId.get(id);
};

const canvas = getById('timeline-canvas');
canvas.getContext = () => ({ setTransform(){}, clearRect(){}, beginPath(){}, moveTo(){}, lineTo(){}, stroke(){}, fillText(){}, fillRect(){}, strokeRect(){} });
const sandbox = getById('page-sandbox');
sandbox.contentWindow = { postMessage(){} };

const confirmCalls = [];
let confirmResult = true;
let deleteMode = 'ok';
const fetchCalls = [];

const windowObj = {
  devicePixelRatio: 1,
  innerWidth: 1280,
  location: { origin: 'http://127.0.0.1:4242', pathname: '/', search: '', hash: '#page=page0001' },
  confirm(msg) {
    confirmCalls.push(msg);
    return confirmResult;
  },
  addEventListener() {},
  matchMedia: () => ({ matches: false }),
};
const historyObj = {
  replaceState(_s, _t, url) {
    const idx = String(url).indexOf('#');
    windowObj.location.hash = idx >= 0 ? String(url).slice(idx) : '';
  },
};

async function fakeFetch(url, opts = {}) {
  const method = (opts.method || 'GET').toUpperCase();
  const headers = opts.headers || {};
  const credentials = opts.credentials || '';
  const body = opts.body !== undefined ? opts.body : null;
  fetchCalls.push({ method, url, headers, credentials, body });

  if (url === '/api/pages') {
    return {
      ok: true, status: 200,
      json: async () => ({
        ok: true,
        pages: [
          { id: 'page0001', title: 'Architecture Note', source_machine: 'alpha', updated_at: 1766000000, sha256: 'a'.repeat(64) },
          { id: 'page0002', title: 'Benchmarks', source_machine: 'alpha', updated_at: 1766000010, sha256: 'b'.repeat(64) },
          { id: 'page0003', title: 'Roadmap', source_machine: 'beta', updated_at: 1766000020, sha256: 'c'.repeat(64) },
        ],
      }),
    };
  }
  if (url.startsWith('/api/pages/') && url.endsWith('/content')) {
    const id = url.split('/')[3];
    return {
      ok: true, status: 200,
      headers: { get: () => 'application/json' },
      json: async () => ({ ok: true, id, title: id, source_machine: 'alpha', html: '<h1>' + id + '</h1>' }),
    };
  }
  if (url.startsWith('/api/pages/') && url.endsWith('/delete') && method === 'POST') {
    const id = url.split('/')[3];
    if (deleteMode === 'locked') {
      return { ok: false, status: 401, json: async () => ({ ok: false, unlock_hint: 'Run syke setup web --open to unlock on this browser.' }) };
    }
    return { ok: true, status: 200, json: async () => ({ ok: true, id, title: id, remote_deleted: true, peers_notified: 1 }) };
  }
  return { ok: true, status: 200, json: async () => ({}) };
}

const documentObj = {
  documentElement: new MiniNode('html'),
  body: new MiniNode('body'),
  createElement: tag => new MiniNode(tag),
  createTextNode: txt => new MiniNode('#text', txt),
  createDocumentFragment: () => new MiniNode('#fragment'),
  getElementById: id => getById(id),
  querySelector: sel => {
    if (sel.startsWith('#')) return getById(sel.slice(1));
    if (sel === 'meta[name="syke-pair-token"]') return { content: 'pair_tok_del_1' };
    return null;
  },
  querySelectorAll: () => [],
};

const ctx = vm.createContext({
  window: windowObj,
  document: documentObj,
  history: historyObj,
  crypto: { randomUUID: () => 'nonce-del-001' },
  localStorage: { getItem: () => null, setItem(){} },
  performance: { now: () => 1000 },
  AbortController,
  CSS: { escape: s => s },
  setTimeout: () => 1, clearTimeout(){}, setInterval: () => 1, clearInterval(){},
  requestAnimationFrame: () => 1,
  getComputedStyle: () => ({ getPropertyValue: () => '' }),
  fetch: fakeFetch,
});
vm.runInContext(script, ctx);

(async () => {
  vm.runInContext('S.section = "pages"', ctx);
  await vm.runInContext('loadPages({ openId: "page0001" })', ctx);
  sandbox.style.display = 'block';
  const removeBtnVisibleWhenOpen = !getById('pages-remove-btn').hidden;

  // 1. Cancel confirm -> zero delete POST and pages stay intact
  confirmResult = false;
  const cancelledRes = await vm.runInContext('removePage("page0001")', ctx);
  const deleteCallsAfterCancel = fetchCalls.filter(c => c.url.endsWith('/delete')).length;
  const countAfterCancel = getById('pages-count').textContent;

  // 2. Click subtle × on non-active page0003 -> stopPropagation prevents opening page0003!
  confirmResult = true;
  const contentCallsBeforeRowX = fetchCalls.filter(c => c.url.endsWith('/content')).length;
  const rowRemoveBtns = getById('pages-list').querySelectorAll('.page-row-remove');
  const rowRemoveCountInitial = rowRemoveBtns.length;
  rowRemoveBtns[2].click();
  await new Promise(resolve => setImmediate(resolve));
  const contentCallsAfterRowX = fetchCalls.filter(c => c.url.endsWith('/content')).length;
  const activeAfterRowX = vm.runInContext('S.activePageId', ctx);
  const countAfterRowX = getById('pages-count').textContent;
  const rowsAfterRowX = getById('pages-list').querySelectorAll('.page-row').length;

  // 3. Remove active page0001 -> opens next remaining page0002
  await vm.runInContext('removePage("page0001")', ctx);
  const activeAfterFirstRemove = vm.runInContext('S.activePageId', ctx);
  const countAfterFirstRemove = getById('pages-count').textContent;
  const hashAfterFirstRemove = windowObj.location.hash;

  // 4. 401 unlock hint handled gracefully
  deleteMode = 'locked';
  await vm.runInContext('removePage("page0002")', ctx);
  const cardAfter401 = getById('pages-state-card').textContent;

  // 5. Remove final active page0002 -> blanks sandbox, clears #page= hash, hides count & Remove btn, shows calm empty state
  deleteMode = 'ok';
  await vm.runInContext('openPage("page0002", { updateHash: true })', ctx);
  sandbox.style.display = 'block';
  await vm.runInContext('removePage("page0002")', ctx);
  const remainingPages = vm.runInContext('S.pages.length', ctx);
  const activeAfterLast = vm.runInContext('S.activePageId', ctx);
  const countHiddenWhenEmpty = getById('pages-count').hidden;
  const removeBtnHiddenWhenEmpty = getById('pages-remove-btn').hidden;
  const sandboxSrcWhenEmpty = sandbox.src;
  const sandboxDisplayWhenEmpty = sandbox.style.display;
  const hashWhenEmpty = windowObj.location.hash;
  const emptyCardText = getById('pages-state-card').textContent;

  const deleteCalls = fetchCalls.filter(c => c.url.endsWith('/delete'));
  console.log(JSON.stringify({
    removeBtnVisibleWhenOpen,
    confirmCalls,
    cancelledRes,
    deleteCallsAfterCancel,
    countAfterCancel,
    rowRemoveCountInitial,
    contentCallsUnchangedByRowX: contentCallsAfterRowX === contentCallsBeforeRowX,
    activeAfterRowX,
    countAfterRowX,
    rowsAfterRowX,
    activeAfterFirstRemove,
    countAfterFirstRemove,
    hashAfterFirstRemove,
    cardAfter401,
    remainingPages,
    activeAfterLast,
    countHiddenWhenEmpty,
    removeBtnHiddenWhenEmpty,
    sandboxSrcWhenEmpty,
    sandboxDisplayWhenEmpty,
    hashWhenEmpty,
    emptyCardText,
    deleteCalls,
  }));
})().catch(err => { console.error(err); process.exit(1); });
"""
    )

    assert result["removeBtnVisibleWhenOpen"] is True
    assert result["cancelledRes"] is False
    assert result["deleteCallsAfterCancel"] == 0
    assert result["countAfterCancel"] == "3"
    assert (
        result["confirmCalls"][0]  # type: ignore[index]
        == 'Remove "Architecture Note" from Syke across your devices?\n\nYour original file on disk stays untouched.'
    )

    assert result["rowRemoveCountInitial"] == 3
    assert result["contentCallsUnchangedByRowX"] is True
    assert result["activeAfterRowX"] == "page0001"
    assert result["countAfterRowX"] == "2"
    assert result["rowsAfterRowX"] == 2

    assert result["activeAfterFirstRemove"] == "page0002"
    assert result["countAfterFirstRemove"] == "1"
    assert result["hashAfterFirstRemove"] == "#page=page0002"

    assert "Run syke setup web --open to unlock on this browser." in str(result["cardAfter401"])

    assert result["remainingPages"] == 0
    assert result["activeAfterLast"] is None
    assert result["countHiddenWhenEmpty"] is True
    assert result["removeBtnHiddenWhenEmpty"] is True
    assert result["sandboxSrcWhenEmpty"] == "about:blank"
    assert result["sandboxDisplayWhenEmpty"] == "none"
    assert "#page=" not in str(result["hashWhenEmpty"])
    assert "No saved pages yet." in str(result["emptyCardText"])

    delete_calls = result["deleteCalls"]
    assert isinstance(delete_calls, list) and len(delete_calls) == 4
    first_del = delete_calls[0]
    assert first_del["method"] == "POST"
    assert first_del["url"] == "/api/pages/page0003/delete"
    assert first_del["credentials"] == "same-origin"
    assert first_del["headers"]["X-Syke-Local"] == "1"
    assert first_del["headers"]["X-Syke-Pair-Token"] == "pair_tok_del_1"
    assert first_del["headers"]["Content-Type"] == "application/json"
    assert first_del["body"] == "{}"


def test_pair_modal_stale_token_recovery_and_retry_button() -> None:
    """Stale syke-pair-token after daemon restart auto-recovers on first click; error shows Try again."""
    result = _run_node_harness(
        r"""
const fs = require('fs');
const vm = require('vm');

const html = fs.readFileSync('syke/runtime/web/index.html', 'utf8');
const scriptMatch = html.match(/<script>([\s\S]*?)<\/script>/);
if (!scriptMatch) throw new Error('missing <script>');
const script = scriptMatch[1].replace(/\bboot\(\);\s*$/, '');

class ClassList {
  constructor() { this.set = new Set(); }
  add(...xs) { xs.forEach(x => this.set.add(x)); }
  remove(...xs) { xs.forEach(x => this.set.delete(x)); }
  toggle(x, f) { if (f === undefined) f = !this.set.has(x); f ? this.set.add(x) : this.set.delete(x); return f; }
  contains(x) { return this.set.has(x); }
}

class MiniNode {
  constructor(tag, text = '') {
    this.tagName = tag.toUpperCase();
    this.id = '';
    this.className = '';
    this.classList = new ClassList();
    this.dataset = {};
    this.attrs = {};
    this.style = {};
    this.hidden = false;
    this.disabled = false;
    this.scrollTop = 42;
    this.childNodes = [];
    this.listeners = new Map();
    this._text = text;
  }
  set textContent(v) { this._text = String(v == null ? '' : v); this.childNodes = []; }
  get textContent() { return this.childNodes.length ? this.childNodes.map(c => c.textContent).join('') : this._text; }
  appendChild(c) { this.childNodes.push(c); return c; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k] ?? null; }
  addEventListener(t, fn) { if (!this.listeners.has(t)) this.listeners.set(t, []); this.listeners.get(t).push(fn); }
  click() { for (const fn of (this.listeners.get('click') || [])) fn({ preventDefault(){}, stopPropagation(){} }); }
  querySelectorAll() { return []; }
}

const byId = new Map();
function getById(id) {
  if (!byId.has(id)) {
    const n = new MiniNode('div');
    n.id = id;
    byId.set(id, n);
  }
  return byId.get(id);
}

const pairModal = new MiniNode('div');
pairModal.scrollTop = 180;
const metaTag = { content: 'OLD_BOOT_TOKEN' };
const pairTabs = ['syke', 'mobile', 'browser'].map(t => {
  const b = new MiniNode('button');
  b.dataset.pairTarget = t;
  return b;
});

const fetchLog = [];
let linuxLocked = false;
let pairStatusMode = 'error';

async function fakeFetch(url, opts = {}) {
  const method = (opts && opts.method) || 'GET';
  const headers = (opts && opts.headers) || {};
  fetchLog.push({ url, method, token: headers['X-Syke-Pair-Token'] || null });

  if (url === '/api/session' && method === 'GET') {
    if (linuxLocked) {
      return { ok: true, status: 200, json: async () => ({ ok: true, authenticated: false, pair_requires_session: true }) };
    }
    return { ok: true, status: 200, json: async () => ({ ok: true, authenticated: false, pair_requires_session: false }) };
  }
  if (url === '/' && method === 'GET') {
    return { ok: true, status: 200, text: async () => '<html><head><meta name="syke-pair-token" content="FRESH_BOOT_TOKEN"></head></html>' };
  }
  if (url === '/api/pair/start' && method === 'POST') {
    if (headers['X-Syke-Pair-Token'] !== 'FRESH_BOOT_TOKEN') {
      return { ok: false, status: 403, json: async () => ({ error: 'missing or invalid pair token' }) };
    }
    return {
      ok: true,
      status: 200,
      json: async () => ({
        ok: true,
        session_id: 'sid-fresh',
        target: 'browser',
        viewer_url: 'https://view.mysyke.com',
        invite_code: 'sp2_freshcode',
        browser_pair_url: 'https://view.mysyke.com/#pair=sp2_freshcode',
      }),
    };
  }
  if (url.startsWith('/api/pair/status')) {
    if (pairStatusMode === 'confirm') {
      return { ok: true, status: 200, json: async () => ({ ok: true, state: 'confirm', device_name: 'Browser', device_os: 'browser', safety_code: '654-321' }) };
    }
    return { ok: true, status: 200, json: async () => ({ ok: true, state: 'error', error: 'Pairing invite expired after 5 minutes.' }) };
  }
  return { ok: true, status: 200, json: async () => ({ ok: true }) };
}

const documentObj = {
  documentElement: new MiniNode('html'),
  body: new MiniNode('body'),
  createElement: tag => new MiniNode(tag),
  createTextNode: txt => new MiniNode('#text', txt),
  createDocumentFragment: () => new MiniNode('#fragment'),
  getElementById: id => getById(id),
  querySelector: sel => {
    if (sel.startsWith('#')) return getById(sel.slice(1));
    if (sel === 'meta[name="syke-pair-token"]') return metaTag;
    if (sel === '.pair-modal') return pairModal;
    return null;
  },
  querySelectorAll: sel => (sel === '.pair-tab' ? pairTabs : []),
};

const ctx = vm.createContext({
  window: { location: { hash: '', pathname: '/', search: '' }, addEventListener(){}, matchMedia: () => ({ matches: false }) },
  document: documentObj,
  history: { replaceState(){} },
  localStorage: { getItem: () => null, setItem(){} },
  performance: { now: () => 1000 },
  AbortController,
  CSS: { escape: s => s },
  setTimeout: () => 1, clearTimeout(){}, setInterval: () => 1, clearInterval(){},
  requestAnimationFrame: () => 1,
  getComputedStyle: () => ({ getPropertyValue: () => '' }),
  fetch: fakeFetch,
});
vm.runInContext(script, ctx);

(async () => {
  // 1. Stale token from previous daemon boot -> auto-refreshes via GET / and succeeds on first open!
  await vm.runInContext('startPairSession("browser")', ctx);
  const bodyAfterRecover = getById('pair-body').textContent;
  const retryHiddenWhenWaiting = getById('pair-retry-btn').hidden;
  const refreshedToken = metaTag.content;

  // 2. Confirm state scrolls modal to top and shows SAS + Approve button
  pairStatusMode = 'confirm';
  pairModal.scrollTop = 180;
  await vm.runInContext('pollPairStatus()', ctx);
  const scrollTopOnConfirm = pairModal.scrollTop;
  const sasOnConfirm = getById('pair-sas').textContent;
  const approveVisible = !getById('pair-approve-btn').hidden;

  // 3. Error state reveals Try again button
  pairStatusMode = 'error';
  await vm.runInContext('pollPairStatus()', ctx);
  const retryVisibleOnError = !getById('pair-retry-btn').hidden;

  // 4. Linux locked mode must NEVER fetch / during refreshLocalPairToken()
  linuxLocked = true;
  const beforeLen = fetchLog.length;
  const linuxRefreshed = await vm.runInContext('refreshLocalPairToken()', ctx);
  const linuxFetches = fetchLog.slice(beforeLen).map(x => x.url);

  console.log(JSON.stringify({
    bodyAfterRecover,
    retryHiddenWhenWaiting,
    refreshedToken,
    scrollTopOnConfirm,
    sasOnConfirm,
    approveVisible,
    retryVisibleOnError,
    linuxRefreshed,
    linuxFetches,
    startTokens: fetchLog.filter(x => x.url === '/api/pair/start').map(x => x.token),
  }));
})().catch(err => { console.error(err); process.exit(1); });
"""
    )

    assert "sp2_freshcode" in str(result["bodyAfterRecover"])
    assert "6-digit safety code and Approve button will appear right here" in str(
        result["bodyAfterRecover"]
    )
    assert result["retryHiddenWhenWaiting"] is True
    assert result["refreshedToken"] == "FRESH_BOOT_TOKEN"
    assert result["startTokens"] == ["OLD_BOOT_TOKEN", "FRESH_BOOT_TOKEN"]
    assert result["scrollTopOnConfirm"] == 0
    assert result["sasOnConfirm"] == "654-321"
    assert result["approveVisible"] is True
    assert result["retryVisibleOnError"] is True
    assert result["linuxRefreshed"] is False
    assert result["linuxFetches"] == ["/api/session"]
