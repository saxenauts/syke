"""Tests for Mac Web UX critical fixes (C1, C2, C3, C6, C8) and polish."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from syke.daemon.daemon import SykeDaemon, _resolve_machine_name
from syke.daemon.web import _ThreadTurnRunner, query_health
from syke.runtime.threads import ThreadManager, WebEventBus
from syke.runtime.workers import WorkerRecord

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_HTML_PATH = REPO_ROOT / "syke" / "runtime" / "web" / "index.html"


def _run_node(js_body: str) -> dict[str, Any]:
    node = shutil.which("node") or str(Path.home() / ".syke" / "bin" / "node")
    if not Path(node).exists() and not shutil.which(node):
        pytest.skip("node binary not available")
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


# ─── C1: Mid-Flight Steer Chronology (SQLite + Live Web UI) ──────────────────


def test_c1_thread_manager_bumps_assistant_seq_past_mid_flight_steers(tmp_path: Path) -> None:
    tm = ThreadManager(tmp_path / "threads.sqlite")
    th = tm.create_thread(title="Steer order test")
    tid = th["id"]

    # 1. Explicit bump_message_to_latest_seq
    q1 = tm.append_message(tid, role="user", text="Initial question")
    a1 = tm.append_message(tid, role="assistant", text="", status="working")
    s1 = tm.append_message(
        tid, role="user", text="Focus on API", worker_meta={"steered": True, "mode": "steer"}
    )
    s2 = tm.append_message(
        tid, role="user", text="Keep it brief", worker_meta={"steer": True, "mode": "follow_up"}
    )
    assert [m["id"] for m in tm.get_messages(tid)] == [q1["id"], a1["id"], s1["id"], s2["id"]]

    # Finalizing assistant automatically bumps seq past mid-flight steers
    finalized = tm.update_message(a1["id"], text="Brief API answer", status="completed")
    assert finalized is not None
    assert finalized["seq"] > s2["seq"]
    ordered = tm.get_messages(tid)
    assert [m["text"] for m in ordered] == [
        "Initial question",
        "Focus on API",
        "Keep it brief",
        "Brief API answer",
    ]

    # Calling bump_message_to_latest_seq on already-latest message is a safe no-op
    same = tm.bump_message_to_latest_seq(tid, a1["id"])
    assert same is not None
    assert same["seq"] == finalized["seq"]

    # 2. Canceled assistant turn after mid-flight steer also bumps past steer
    q2 = tm.append_message(tid, role="user", text="Second question")
    a2 = tm.append_message(tid, role="assistant", text="", status="working")
    tm.begin_active_turn(tid, msg_id=a2["id"], cancel_event=threading.Event())
    s3 = tm.append_message(tid, role="user", text="Wait stop", worker_meta={"steered": True})
    canceled = tm.update_message(a2["id"], text="Partial", status="canceled")
    tm.end_active_turn(tid, msg_id=a2["id"])
    assert canceled is not None
    assert canceled["seq"] > s3["seq"]
    tail = tm.get_messages(tid)[-3:]
    assert [m["id"] for m in tail] == [q2["id"], s3["id"], a2["id"]]

    # 3. Direct bump_message_to_latest_seq works even without terminal status
    th2 = tm.create_thread(title="Direct bump")
    tid2 = th2["id"]
    u_a = tm.append_message(tid2, role="user", text="Q")
    m_a = tm.append_message(tid2, role="assistant", text="working", status="working")
    u_b = tm.append_message(tid2, role="user", text="Steer", worker_meta={"steered": True})
    bumped = tm.bump_message_to_latest_seq(tid2, m_a["id"])
    assert bumped is not None
    assert bumped["seq"] > u_b["seq"]
    assert [m["id"] for m in tm.get_messages(tid2)] == [u_a["id"], u_b["id"], m_a["id"]]

    # 4. Never bumps an older assistant turn past a newer assistant turn
    th3 = tm.create_thread(title="No cross-turn jump")
    tid3 = th3["id"]
    tm.append_message(tid3, role="user", text="Turn 1 Q")
    a_old = tm.append_message(tid3, role="assistant", text="Turn 1 A", status="working")
    tm.append_message(tid3, role="user", text="Turn 2 Q")
    a_new = tm.append_message(tid3, role="assistant", text="Turn 2 A", status="working")
    updated_old = tm.update_message(a_old["id"], text="Turn 1 done", status="completed")
    assert updated_old is not None
    assert updated_old["seq"] < a_new["seq"]


def test_c1_live_web_ui_inserts_steered_user_before_working_assistant_in_node() -> None:
    res = _run_node(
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
    this.value = '';
    this.placeholder = '';
    this.scrollTop = 0;
    this.clientHeight = 300;
    this.scrollHeight = 300;
    this.classList = {
      contains: n => this.className.split(/\s+/).includes(n),
      add: n => { this.className = [...new Set([...this.className.split(/\s+/).filter(Boolean), n])].join(' '); },
      remove: n => { this.className = this.className.split(/\s+/).filter(v => v !== n).join(' '); },
      toggle: (n, f) => { const on = f === undefined ? !this.classList.contains(n) : !!f; this.classList[on ? 'add' : 'remove'](n); return on; },
    };
  }
  get textContent() { return this.nodeType === 3 ? this.nodeValue : this.childNodes.map(c => c.textContent).join(''); }
  set textContent(v) { this.childNodes = []; if (v !== '' && v != null) this.appendChild(new MiniNode('#text', String(v))); }
  appendChild(c) { c.parentNode = this; this.childNodes.push(c); return c; }
  setAttribute(k, v) { this.attributes[k] = String(v); if (k === 'id') this.id = String(v); if (k === 'class') this.className = String(v); }
  removeAttribute(k) { delete this.attributes[k]; }
  addEventListener() {}
  querySelectorAll() { return []; }
  querySelector() { return null; }
  contains() { return false; }
  focus() {}
}

const byId = new Map();
const getById = id => {
  if (!byId.has(id)) { const n = new MiniNode('div'); n.id = id; byId.set(id, n); }
  return byId.get(id);
};
getById('timeline-canvas').getContext = () => ({ setTransform(){}, clearRect(){}, beginPath(){}, moveTo(){}, lineTo(){}, stroke(){}, fillText(){}, fillRect(){}, strokeRect(){} });

const fetchMock = async (url, opts = {}) => {
  if (url === '/api/threads/th-1/message') {
    return {
      ok: true, status: 200,
      json: async () => ({
        ok: true, steered: true, thread_id: 'th-1',
        message: { id: 'u-steer-1', role: 'user', text: 'Use bullets', status: 'completed', meta: { steered: true }, created_at: 1766000010 },
      }),
    };
  }
  return { ok: true, status: 200, json: async () => ({}) };
};

const ctx = vm.createContext({
  window: { devicePixelRatio: 1, addEventListener(){}, matchMedia: () => ({ matches: false }) },
  document: {
    documentElement: new MiniNode('html'), body: new MiniNode('body'),
    createElement: tag => new MiniNode(tag), createTextNode: txt => new MiniNode('#text', txt),
    getElementById: getById, querySelector: s => s.startsWith('#') ? getById(s.slice(1)) : null, querySelectorAll: () => [],
  },
  fetch: fetchMock, CSS: { escape: s => s }, AbortController,
  localStorage: { getItem: () => null, setItem(){}, removeItem(){} },
  performance: { now: () => 1000 },
  setTimeout: () => 1, clearTimeout(){}, setInterval: () => 1, clearInterval(){},
  requestAnimationFrame: () => 1, getComputedStyle: () => ({ getPropertyValue: () => '' }),
});
vm.runInContext(script, ctx);

(async () => {
  vm.runInContext(`
    S.threadsApiAvailable = true;
    S.activeThreadId = "th-1";
    S.threads = [{ id: "th-1", title: "Chat", target_kind: "local", target_peer: "", status: "working" }];
    S.askMessages = [
      mapPersistedMessage({ id: "u-1", role: "user", text: "Initial Q", status: "completed", created_at: 1766000001 }),
      mapPersistedMessage({ id: "a-1", role: "assistant", text: "Working...", status: "working", created_at: 1766000002 }),
    ];
  `, ctx);

  await vm.runInContext('submitAsk("Use bullets")', ctx);
  // Duplicate SSE thread_updated for the same steer must not duplicate or invert
  vm.runInContext(`handleSsePacket({
    type: "thread_updated", id: "ev1",
    data: { thread_id: "th-1", steered: true, message: { id: "u-steer-1", role: "user", text: "Use bullets", status: "completed", meta: { steered: true }, created_at: 1766000010 } }
  })`, ctx);
  // Second steer arriving via SSE must also insert right before a-1
  vm.runInContext(`handleSsePacket({
    type: "thread_updated", id: "ev2",
    data: { thread_id: "th-1", steered: true, message: { id: "u-steer-2", role: "user", text: "Short too", status: "completed", meta: { steer: true }, created_at: 1766000012 } }
  })`, ctx);

  const ids = vm.runInContext('S.askMessages.map(m => m.id)', ctx);
  const steeredFlags = vm.runInContext('S.askMessages.map(m => !!m.steered)', ctx);
  console.log(JSON.stringify({ ids, steeredFlags }));
})().catch(e => { console.error(e); process.exit(1); });
"""
    )
    assert res["ids"] == ["u-1", "u-steer-1", "u-steer-2", "a-1"]
    assert res["steeredFlags"] == [False, True, True, False]


# ─── C2: Background Worker Completion Machine Name, Clean Prose & Live SSE ───


def test_c2_worker_completion_resolves_machine_name_clean_prose_and_publishes_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    net_dir = home / ".syke" / "network"
    net_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))

    # Fallback without devices.json strips .local and never returns "local"
    monkeypatch.setattr("syke.daemon.daemon.socket.gethostname", lambda: "dev-box.local")
    assert _resolve_machine_name(home=home) == "dev-box"

    # With devices.json present, uses this_device.name
    (net_dir / "devices.json").write_text(
        json.dumps({"this_device": {"name": "alpha-workstation"}}),
        encoding="utf-8",
    )
    assert _resolve_machine_name(home=home) == "alpha-workstation"

    bus = WebEventBus()
    tm = ThreadManager(tmp_path / "threads.sqlite", event_bus=bus)
    tid = tm.create_thread(title="Worker test")["id"]

    daemon = SykeDaemon("unix_user_should_not_appear")
    daemon._thread_manager = tm

    sub = bus.subscribe()
    assert sub is not None
    q, _ = sub

    rec = WorkerRecord(
        worker_id="wrk_101",
        thread_id=tid,
        kind="local",
        label="Audit deploy logs",
        task="Inspect recent deploy logs",
        target_peer=None,
        status="completed",
        status_message="Done",
        summary="All 3 services are healthy and serving traffic.",
    )
    daemon._on_worker_completed(rec)

    msgs = tm.get_messages(tid)
    assert len(msgs) == 1
    msg = msgs[0]
    assert msg["target_machine"] == "alpha-workstation"
    assert msg["target_machine"] != "local"
    assert msg["target_machine"] != "unix_user_should_not_appear"
    assert msg["text"] == "All 3 services are healthy and serving traffic."
    assert "**[Background:" not in msg["text"]
    assert msg["meta"]["worker_id"] == "wrk_101"
    assert msg["meta"]["worker_task"] == "Audit deploy logs"
    assert msg["meta"]["worker_peer"] == ""

    # Both thread_updated (with assistant_message) AND turn_done must be published!
    events = []
    while not q.empty():
        ev = q.get_nowait()
        if ev is not None:
            events.append(ev)
    ev_types = [e["type"] for e in events]
    assert "thread_updated" in ev_types
    assert "turn_done" in ev_types
    tu = next(e for e in events if e["type"] == "thread_updated")
    assert tu["data"]["assistant_message"]["id"] == msg["id"]
    assert tu["data"]["thread"]["id"] == tid
    td = next(e for e in events if e["type"] == "turn_done")
    assert td["data"]["msg_id"] == msg["id"]
    assert td["data"]["text"] == msg["text"]
    assert td["data"]["message"]["id"] == msg["id"]

    # Failed worker also omits robotic **[Background: ...]** prefix
    fail_rec = WorkerRecord(
        worker_id="wrk_102",
        thread_id=tid,
        kind="local",
        label="Check disk",
        task="Check disk",
        status="failed",
        status_message="Failed",
        error="Permission denied on archive mount",
    )
    daemon._on_worker_completed(fail_rec)
    fail_msg = tm.get_messages(tid)[-1]
    assert fail_msg["status"] == "error"
    assert "**[Background:" not in fail_msg["text"]
    assert fail_msg["text"] == "Permission denied on archive mount"
    assert fail_msg["meta"]["worker_task"] == "Check disk"


def test_c2_index_html_turn_done_appends_missing_background_worker_message_in_node() -> None:
    res = _run_node(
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
    this.scrollTop = 0;
    this.clientHeight = 300;
    this.scrollHeight = 300;
    this.classList = {
      contains: n => this.className.split(/\s+/).includes(n),
      add: n => { this.className = [...new Set([...this.className.split(/\s+/).filter(Boolean), n])].join(' '); },
      remove: n => { this.className = this.className.split(/\s+/).filter(v => v !== n).join(' '); },
      toggle: (n, f) => { const on = f === undefined ? !this.classList.contains(n) : !!f; this.classList[on ? 'add' : 'remove'](n); return on; },
    };
  }
  get textContent() { return this.nodeType === 3 ? this.nodeValue : this.childNodes.map(c => c.textContent).join(''); }
  set textContent(v) { this.childNodes = []; if (v !== '' && v != null) this.appendChild(new MiniNode('#text', String(v))); }
  appendChild(c) { c.parentNode = this; this.childNodes.push(c); return c; }
  setAttribute(k, v) { this.attributes[k] = String(v); if (k === 'id') this.id = String(v); if (k === 'class') this.className = String(v); }
  removeAttribute(k) { delete this.attributes[k]; }
  addEventListener() {}
  querySelectorAll(sel) {
    const out = [];
    const walk = n => {
      for (const c of n.childNodes) {
        if (c.nodeType === 1) {
          if (sel.startsWith('.') && c.classList.contains(sel.slice(1))) out.push(c);
          walk(c);
        }
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  contains() { return false; }
  focus() {}
}

const byId = new Map();
const getById = id => {
  if (!byId.has(id)) { const n = new MiniNode('div'); n.id = id; byId.set(id, n); }
  return byId.get(id);
};
getById('timeline-canvas').getContext = () => ({ setTransform(){}, clearRect(){}, beginPath(){}, moveTo(){}, lineTo(){}, stroke(){}, fillText(){}, fillRect(){}, strokeRect(){} });

const ctx = vm.createContext({
  window: { devicePixelRatio: 1, addEventListener(){}, matchMedia: () => ({ matches: false }) },
  document: {
    documentElement: new MiniNode('html'), body: new MiniNode('body'),
    createElement: tag => new MiniNode(tag), createTextNode: txt => new MiniNode('#text', txt),
    getElementById: getById, querySelector: s => s.startsWith('#') ? getById(s.slice(1)) : null, querySelectorAll: () => [],
  },
  fetch: async () => ({ ok: true, status: 200, json: async () => ({}) }),
  CSS: { escape: s => s }, AbortController,
  localStorage: { getItem: () => null, setItem(){}, removeItem(){} },
  performance: { now: () => 1000 },
  setTimeout: () => 1, clearTimeout(){}, setInterval: () => 1, clearInterval(){},
  requestAnimationFrame: () => 1, getComputedStyle: () => ({ getPropertyValue: () => '' }),
});
vm.runInContext(script, ctx);

vm.runInContext(`
  S.machineName = "alpha-workstation";
  S.activeThreadId = "th-idle";
  S.threads = [{ id: "th-idle", title: "Idle thread", target_kind: "local", target_peer: "", status: "idle" }];
  S.askMessages = [
    mapPersistedMessage({ id: "u1", role: "user", text: "Run check", status: "completed", created_at: 1766000001 }),
    mapPersistedMessage({ id: "a1", role: "assistant", text: "Started worker", status: "completed", created_at: 1766000002 }),
  ];
  // turn_done arrives on idle thread for a new background worker message not yet in S.askMessages
  handleSsePacket({
    type: "turn_done", id: "td-1",
    data: {
      thread_id: "th-idle",
      msg_id: "wrk-msg-1",
      worker_id: "wrk_1",
      status: "completed",
      text: "Background audit passed with zero warnings.",
      message: {
        id: "wrk-msg-1", role: "assistant", status: "completed",
        text: "Background audit passed with zero warnings.",
        target_machine: "alpha-workstation",
        created_at: 1766000050,
        meta: { worker_id: "wrk_1", worker_task: "Nightly audit" },
      },
    },
  });
  // Text-only turn_done without message object also appends cleanly
  handleSsePacket({
    type: "turn_done", id: "td-2",
    data: {
      thread_id: "th-idle",
      msg_id: "wrk-msg-2",
      worker_id: "wrk_2",
      status: "completed",
      text: "Second worker done.",
    },
  });
`, ctx);

const ids = vm.runInContext('S.askMessages.map(m => m.id)', ctx);
const threadText = getById('ask-thread').textContent;
const workerPills = getById('ask-thread').querySelectorAll('.ask-msg-worker-pill').map(n => n.textContent);
console.log(JSON.stringify({ ids, threadText, workerPills }));
"""
    )
    assert res["ids"] == ["u1", "a1", "wrk-msg-1", "wrk-msg-2"]
    assert "Background audit passed with zero warnings." in res["threadText"]
    assert "Second worker done." in res["threadText"]
    assert res["workerPills"] == ["Nightly audit"]


# ─── C3: Live Phone-to-Mac Thread Updates + Metadata Parity ──────────────────


def test_c3_live_phone_to_mac_thread_updates_metadata_and_retry_in_node() -> None:
    res = _run_node(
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
    this.scrollTop = 0;
    this.clientHeight = 300;
    this.scrollHeight = 300;
    this.classList = {
      contains: n => this.className.split(/\s+/).includes(n),
      add: n => { this.className = [...new Set([...this.className.split(/\s+/).filter(Boolean), n])].join(' '); },
      remove: n => { this.className = this.className.split(/\s+/).filter(v => v !== n).join(' '); },
      toggle: (n, f) => { const on = f === undefined ? !this.classList.contains(n) : !!f; this.classList[on ? 'add' : 'remove'](n); return on; },
    };
  }
  get textContent() { return this.nodeType === 3 ? this.nodeValue : this.childNodes.map(c => c.textContent).join(''); }
  set textContent(v) { this.childNodes = []; if (v !== '' && v != null) this.appendChild(new MiniNode('#text', String(v))); }
  appendChild(c) { c.parentNode = this; this.childNodes.push(c); return c; }
  setAttribute(k, v) { this.attributes[k] = String(v); if (k === 'id') this.id = String(v); if (k === 'class') this.className = String(v); }
  removeAttribute(k) { delete this.attributes[k]; }
  addEventListener() {}
  querySelectorAll(sel) {
    const out = [];
    const walk = n => {
      for (const c of n.childNodes) {
        if (c.nodeType === 1) {
          if (sel.startsWith('.') && c.classList.contains(sel.slice(1))) out.push(c);
          if (sel === 'button' && c.tagName === 'BUTTON') out.push(c);
          walk(c);
        }
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  contains() { return false; }
  focus() {}
}

const byId = new Map();
const getById = id => {
  if (!byId.has(id)) { const n = new MiniNode('div'); n.id = id; byId.set(id, n); }
  return byId.get(id);
};
getById('timeline-canvas').getContext = () => ({ setTransform(){}, clearRect(){}, beginPath(){}, moveTo(){}, lineTo(){}, stroke(){}, fillText(){}, fillRect(){}, strokeRect(){} });

const fetchMock = async (url) => {
  if (url === '/api/threads/th-reloaded') {
    return {
      ok: true, status: 200,
      json: async () => ({
        ok: true, active: false,
        thread: { id: 'th-reloaded', title: 'Retry test', target_kind: 'local', target_peer: '', space_id: '', status: 'idle' },
        messages: [
          { id: 'r-u1', role: 'user', text: 'Why did build fail?', status: 'completed', origin_device: 'Pocket Phone', created_at: 1766000100 },
          { id: 'r-a1', role: 'assistant', text: '', status: 'failed', status_message: 'Timeout', meta: { error: 'Provider timeout' }, created_at: 1766000105 },
        ],
        workers: [],
      }),
    };
  }
  return { ok: true, status: 200, json: async () => ({}) };
};

const ctx = vm.createContext({
  window: { devicePixelRatio: 1, addEventListener(){}, matchMedia: () => ({ matches: false }) },
  document: {
    documentElement: new MiniNode('html'), body: new MiniNode('body'),
    createElement: tag => new MiniNode(tag), createTextNode: txt => new MiniNode('#text', txt),
    getElementById: getById, querySelector: s => s.startsWith('#') ? getById(s.slice(1)) : null, querySelectorAll: () => [],
  },
  fetch: fetchMock, CSS: { escape: s => s }, AbortController,
  localStorage: { getItem: () => null, setItem(){}, removeItem(){} },
  performance: { now: () => 1000 },
  setTimeout: () => 1, clearTimeout(){}, setInterval: () => 1, clearInterval(){},
  requestAnimationFrame: () => 1, getComputedStyle: () => ({ getPropertyValue: () => '' }),
});
vm.runInContext(script, ctx);

(async () => {
  vm.runInContext(`
    S.machineName = "alpha-workstation";
    S.activeThreadId = "th-live";
    S.threads = [{ id: "th-live", title: "Phone chat", target_kind: "local", target_peer: "", status: "idle" }];
    S.askMessages = [];

    // Phone starts a turn -> thread_updated carries user_message + assistant_message
    handleSsePacket({
      type: "thread_updated", id: "e1",
      data: {
        thread_id: "th-live",
        user_message: { id: "p-u1", role: "user", text: "Check inbox", status: "completed", origin_device: "Pocket Phone", created_at: 1766000010 },
        assistant_message: { id: "p-a1", role: "assistant", text: "", status: "working", status_message: "Thinking…", target_machine: "alpha-workstation", created_at: 1766000011 },
      },
    });

    // Phone steers mid-flight with meta.steer = true -> inserts BEFORE working assistant!
    handleSsePacket({
      type: "thread_updated", id: "e2",
      data: {
        thread_id: "th-live",
        message: { id: "p-u2", role: "user", text: "Only urgent ones", status: "completed", origin_device: "Pocket Phone", meta: { steer: true }, created_at: 1766000015 },
      },
    });
  `, ctx);

  const liveIds = vm.runInContext('S.askMessages.map(m => m.id)', ctx);
  const originBadges = getById('ask-thread').querySelectorAll('.ask-msg-origin-badge').map(n => n.textContent);
  const timeNodesCount = getById('ask-thread').querySelectorAll('.ask-msg-time').length;
  const steerTags = getById('ask-thread').querySelectorAll('.ask-msg-steer-tag').map(n => n.textContent);

  // Reloading a thread with a failed turn derives question so Retry button renders!
  await vm.runInContext('openThread("th-reloaded")', ctx);
  const derivedQuestion = vm.runInContext('S.askMessages[1].question', ctx);
  const buttons = getById('ask-thread').querySelectorAll('button').map(b => b.textContent);

  console.log(JSON.stringify({ liveIds, originBadges, timeNodesCount, steerTags, derivedQuestion, buttons }));
})().catch(e => { console.error(e); process.exit(1); });
"""
    )
    assert res["liveIds"] == ["p-u1", "p-u2", "p-a1"]
    assert res["originBadges"] == ["from Pocket Phone", "from Pocket Phone"]
    assert res["timeNodesCount"] >= 2
    assert res["steerTags"] == ["steered mid-flight"]
    assert res["derivedQuestion"] == "Why did build fail?"
    assert "Retry" in res["buttons"]


# ─── C6: Ask View Cleanup, Delete Confirm & Concurrent Remote-Send Fix ───────


def test_c6_ask_view_no_clear_btn_delete_confirm_and_remote_composer_in_node() -> None:
    html = WEB_HTML_PATH.read_text(encoding="utf-8")
    assert 'id="ask-clear-btn"' not in html
    assert 'id="ask-new-thread-btn"' in html

    res = _run_node(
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
    this.value = '';
    this.placeholder = '';
    this.scrollTop = 0;
    this.clientHeight = 300;
    this.scrollHeight = 300;
    this.classList = {
      contains: n => this.className.split(/\s+/).includes(n),
      add: n => { this.className = [...new Set([...this.className.split(/\s+/).filter(Boolean), n])].join(' '); },
      remove: n => { this.className = this.className.split(/\s+/).filter(v => v !== n).join(' '); },
      toggle: (n, f) => { const on = f === undefined ? !this.classList.contains(n) : !!f; this.classList[on ? 'add' : 'remove'](n); return on; },
    };
  }
  get textContent() { return this.nodeType === 3 ? this.nodeValue : this.childNodes.map(c => c.textContent).join(''); }
  set textContent(v) { this.childNodes = []; if (v !== '' && v != null) this.appendChild(new MiniNode('#text', String(v))); }
  appendChild(c) { c.parentNode = this; this.childNodes.push(c); return c; }
  setAttribute(k, v) { this.attributes[k] = String(v); if (k === 'id') this.id = String(v); if (k === 'class') this.className = String(v); }
  removeAttribute(k) { delete this.attributes[k]; }
  addEventListener() {}
  querySelectorAll() { return []; }
  querySelector() { return null; }
  contains() { return false; }
  focus() {}
}

const byId = new Map();
const getById = id => {
  if (!byId.has(id)) { const n = new MiniNode('div'); n.id = id; byId.set(id, n); }
  return byId.get(id);
};
getById('timeline-canvas').getContext = () => ({ setTransform(){}, clearRect(){}, beginPath(){}, moveTo(){}, lineTo(){}, stroke(){}, fillText(){}, fillRect(){}, strokeRect(){} });

const confirmMsgs = [];
let confirmNext = false;
const fetchCalls = [];
const fetchMock = async (url, opts = {}) => {
  const method = (opts.method || 'GET').toUpperCase();
  const body = opts.body ? JSON.parse(opts.body) : null;
  fetchCalls.push({ method, url, body });
  if (url === '/api/threads/th-del' && method === 'DELETE') {
    return { ok: true, status: 200, json: async () => ({ ok: true, deleted: true }) };
  }
  if (url === '/api/threads/th-peer/message' && method === 'POST') {
    return { ok: true, status: 202, json: async () => ({ ok: true, queued: true, status_message: 'Queued follow-up for peer-b…' }) };
  }
  return { ok: true, status: 200, json: async () => ({}) };
};

const ctx = vm.createContext({
  window: {
    devicePixelRatio: 1,
    addEventListener(){},
    matchMedia: () => ({ matches: false }),
    confirm(msg) { confirmMsgs.push(msg); return confirmNext; },
  },
  document: {
    documentElement: new MiniNode('html'), body: new MiniNode('body'),
    createElement: tag => new MiniNode(tag), createTextNode: txt => new MiniNode('#text', txt),
    getElementById: getById, querySelector: s => s.startsWith('#') ? getById(s.slice(1)) : null, querySelectorAll: () => [],
  },
  fetch: fetchMock, CSS: { escape: s => s }, AbortController,
  localStorage: { getItem: () => null, setItem(){}, removeItem(){} },
  performance: { now: () => 1000 },
  setTimeout: () => 1, clearTimeout(){}, setInterval: () => 1, clearInterval(){},
  requestAnimationFrame: () => 1, getComputedStyle: () => ({ getPropertyValue: () => '' }),
});
vm.runInContext(script, ctx);

(async () => {
  vm.runInContext(`
    S.threadsApiAvailable = true;
    S.activeThreadId = "th-del";
    S.threads = [{ id: "th-del", title: "Important Notes", target_kind: "local", target_peer: "", status: "idle" }];
  `, ctx);

  confirmNext = false;
  const cancelledRes = await vm.runInContext('deleteActiveThread()', ctx);
  const deletesAfterCancel = fetchCalls.filter(c => c.method === 'DELETE').length;

  confirmNext = true;
  const confirmedRes = await vm.runInContext('deleteActiveThread()', ctx);
  const deletesAfterConfirm = fetchCalls.filter(c => c.method === 'DELETE').length;

  // Remote peer working thread supports steering/queuing cleanly
  vm.runInContext(`
    S.activeThreadId = "th-peer";
    S.askTarget = "peer-b";
    S.threads = [{ id: "th-peer", title: "Peer chat", target_kind: "peer", target_peer: "peer-b", status: "working" }];
    S.askMessages = [
      mapPersistedMessage({ id: "pu1", role: "user", text: "Check peer", status: "completed" }),
      mapPersistedMessage({ id: "pa1", role: "assistant", text: "", status: "working", status_message: "peer-b is thinking…" }),
    ];
    updateAskComposerState();
  `, ctx);
  const remoteSendLabel = getById('ask-send-btn').textContent;
  await vm.runInContext('submitAsk("Also check disk")', ctx);
  const remotePost = fetchCalls.find(c => c.url === '/api/threads/th-peer/message');
  const statusAfterQueue = vm.runInContext('S.askMessages[1].statusMessage', ctx);

  console.log(JSON.stringify({
    confirmMsgs,
    cancelledRes,
    deletesAfterCancel,
    confirmedRes,
    deletesAfterConfirm,
    remoteSendLabel,
    remotePostMode: remotePost && remotePost.body && remotePost.body.mode,
    statusAfterQueue,
  }));
})().catch(e => { console.error(e); process.exit(1); });
"""
    )
    assert res["cancelledRes"] is False
    assert res["deletesAfterCancel"] == 0
    assert res["confirmedRes"] is True
    assert res["deletesAfterConfirm"] == 1
    assert any("Important Notes" in m for m in res["confirmMsgs"])
    assert res["remoteSendLabel"] == "Steer"
    assert res["remotePostMode"] == "steer"
    assert "Queued follow-up for peer-b" in res["statusAfterQueue"]


def test_c6_concurrent_remote_turn_never_clobbers_active_remote_and_steers_or_queues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tm = ThreadManager(tmp_path / "threads.sqlite")
    tid = tm.create_thread(target_kind="peer", target_peer="peer-b")["id"]

    job_states: dict[str, dict[str, Any]] = {}
    state_lock = threading.Lock()
    ask_calls: list[dict[str, Any]] = []

    class _FakeOutbox:
        def get_remote_job(self, job_id: str) -> dict[str, Any] | None:
            with state_lock:
                st = job_states.get(job_id)
                return dict(st) if st is not None else None

    monkeypatch.setattr("syke.net.outbox.NetOutboxDB", lambda: _FakeOutbox())

    def _fake_peer_ask(req: dict[str, Any]) -> dict[str, Any]:
        ask_calls.append(dict(req))
        jid = f"ask_remote_{len(ask_calls)}"
        rec = {
            "job_id": jid,
            "direction": "outbound",
            "target_name": "peer-b",
            "target_pubkey": "ab" * 32,
            "status": "working",
            "status_message": "peer-b is thinking…",
            "partial_text": "",
            "partial_seq": 0,
            "answer": "",
            "error": "",
            "created_at": int(time.time()),
            "updated_at": int(time.time()),
        }
        with state_lock:
            job_states[jid] = rec
        return dict(rec)

    # Case A: live remote steer succeeds -> does NOT clobber _active_remote, appends steered msg
    steered_payloads: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "syke.daemon.web._steer_outbound_remote_job",
        lambda **kw: steered_payloads.append(kw) or True,
    )

    runner = _ThreadTurnRunner("tester", tm, peer_ask_fn=_fake_peer_ask)
    st1, body1 = runner.send_message(tid, text="First remote ask", target_peer="peer-b")
    assert st1 == 202
    with runner._lock:
        active_before = dict(runner._active_remote[tid])

    st_steer, body_steer = runner.send_message(
        tid, text="Narrow to logs", mode="steer", target_peer="peer-b"
    )
    assert st_steer == 200
    assert body_steer["steered"] is True
    assert body_steer["remote"] is True
    assert len(steered_payloads) == 1
    assert steered_payloads[0]["job_id"] == body1["job_id"]
    with runner._lock:
        assert runner._active_remote[tid]["job_id"] == active_before["job_id"]
        assert runner._active_remote[tid]["msg_id"] == active_before["msg_id"]

    # Complete turn 1 -> assistant seq is bumped past the steered user message!
    with state_lock:
        job_states["ask_remote_1"]["status"] = "completed"
        job_states["ask_remote_1"]["answer"] = "Narrowed log answer"
    deadline = time.monotonic() + 3.0
    while runner.is_active(tid) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not runner.is_active(tid)
    assert [m["text"] for m in tm.get_messages(tid)] == [
        "First remote ask",
        "Narrow to logs",
        "Narrowed log answer",
    ]

    # Case B: remote steer unavailable -> queues sequentially without clobbering _active_remote
    monkeypatch.setattr("syke.daemon.web._steer_outbound_remote_job", lambda **_kw: False)
    tid2 = tm.create_thread(target_kind="peer", target_peer="peer-b")["id"]
    st_a, body_a = runner.send_message(tid2, text="Remote turn A", target_peer="peer-b")
    assert st_a == 202
    with runner._lock:
        orig_job_id = runner._active_remote[tid2]["job_id"]
        orig_cancel = runner._active_remote[tid2]["cancel_event"]

    st_b, body_b = runner.send_message(tid2, text="Remote turn B", target_peer="peer-b")
    assert st_b == 202
    assert body_b["queued"] is True
    assert body_b["queue_position"] == 1
    with runner._lock:
        assert runner._active_remote[tid2]["job_id"] == orig_job_id
        assert runner._active_remote[tid2]["cancel_event"] is orig_cancel

    # Finish turn A -> queued turn B starts automatically and runs sequentially
    with state_lock:
        job_states[orig_job_id]["status"] = "completed"
        job_states[orig_job_id]["answer"] = "Answer A"

    deadline = time.monotonic() + 3.0
    while len(ask_calls) < 3 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert len(ask_calls) == 3
    assert ask_calls[2]["question"] == "Remote turn B"

    with state_lock:
        job_states["ask_remote_3"]["status"] = "completed"
        job_states["ask_remote_3"]["answer"] = "Answer B"
    deadline = time.monotonic() + 3.0
    while runner.is_active(tid2) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not runner.is_active(tid2)
    assert [m["text"] for m in tm.get_messages(tid2)] == [
        "Remote turn A",
        "Answer A",
        "Remote turn B",
        "Answer B",
    ]


# ─── C8: Pairing Modal Defaults to Phone / Tablet & Clear 1-Scan Copy ────────


def test_c8_pairing_modal_defaults_to_mobile_and_1scan_copy_in_node() -> None:
    html = WEB_HTML_PATH.read_text(encoding="utf-8")
    assert "Scan pairing QR" not in html
    assert re.search(
        r'<button[^>]*class="pair-tab active"[^>]*data-pair-target="mobile"',
        html,
    )

    res = _run_node(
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
    this.attributes = {};
    this.dataset = {};
    this.style = {};
    this.className = '';
    this.hidden = false;
    this.classList = {
      contains: n => this.className.split(/\s+/).includes(n),
      add: n => { this.className = [...new Set([...this.className.split(/\s+/).filter(Boolean), n])].join(' '); },
      remove: n => { this.className = this.className.split(/\s+/).filter(v => v !== n).join(' '); },
      toggle: (n, f) => { const on = f === undefined ? !this.classList.contains(n) : !!f; this.classList[on ? 'add' : 'remove'](n); return on; },
    };
  }
  get textContent() { return this.nodeType === 3 ? this.nodeValue : this.childNodes.map(c => c.textContent).join(''); }
  set textContent(v) { this.childNodes = []; if (v !== '' && v != null) this.appendChild(new MiniNode('#text', String(v))); }
  appendChild(c) { this.childNodes.push(c); return c; }
  setAttribute(k, v) { this.attributes[k] = String(v); if (k === 'id') this.id = String(v); }
  addEventListener() {}
  querySelectorAll() { return []; }
}

const byId = new Map();
const getById = id => {
  if (!byId.has(id)) { const n = new MiniNode('div'); n.id = id; byId.set(id, n); }
  return byId.get(id);
};
getById('timeline-canvas').getContext = () => ({ setTransform(){}, clearRect(){}, beginPath(){}, moveTo(){}, lineTo(){}, stroke(){}, fillText(){}, fillRect(){}, strokeRect(){} });

const targetsStarted = [];
const ctx = vm.createContext({
  window: { devicePixelRatio: 1, addEventListener(){}, matchMedia: () => ({ matches: false }) },
  document: {
    documentElement: new MiniNode('html'), body: new MiniNode('body'),
    createElement: tag => new MiniNode(tag), createTextNode: txt => new MiniNode('#text', txt),
    getElementById: getById, querySelector: s => s.startsWith('#') ? getById(s.slice(1)) : null, querySelectorAll: () => [],
  },
  fetch: async (url, opts = {}) => {
    if (url === '/api/pair/start') {
      const body = JSON.parse(opts.body || '{}');
      targetsStarted.push(body.target);
      return {
        ok: true, status: 200,
        json: async () => ({
          ok: true, session_id: 'sid-1', target: body.target,
          viewer_url: 'https://view.mysyke.com', invite_code: 'sp2_abc',
          qr_data_uri: 'data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=',
        }),
      };
    }
    return { ok: true, status: 200, json: async () => ({ ok: true }) };
  },
  CSS: { escape: s => s }, AbortController, URL,
  localStorage: { getItem: () => null, setItem(){}, removeItem(){} },
  performance: { now: () => 1000 },
  setTimeout: () => 1, clearTimeout(){}, setInterval: () => 1, clearInterval(){},
  requestAnimationFrame: () => 1, getComputedStyle: () => ({ getPropertyValue: () => '' }),
});
vm.runInContext(script, ctx);

(async () => {
  vm.runInContext('openPairModal()', ctx);
  await new Promise(r => setImmediate(r));
  const bodyText = getById('pair-body').textContent;
  console.log(JSON.stringify({ targetsStarted, bodyText }));
})().catch(e => { console.error(e); process.exit(1); });
"""
    )
    assert res["targetsStarted"] == ["mobile"]
    assert "Scan pairing QR" not in res["bodyText"]
    assert "A 6-digit code and Approve button will appear right here." in res["bodyText"]


# ─── High-Impact Mac Web UI Polish ───────────────────────────────────────────


def test_polish_health_machine_name_no_graph_flash_autoping_and_rich_safe_markdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. query_health includes machine_name from devices.json (fallback hostname without .local)
    home = tmp_path / "home"
    net_dir = home / ".syke" / "network"
    net_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr("syke.daemon.web.socket.gethostname", lambda: "studio-host.local")

    h_fallback = query_health(str(tmp_path / "missing.db"), "unix_acct")
    assert h_fallback["machine_name"] == "studio-host"

    (net_dir / "devices.json").write_text(
        json.dumps({"this_device": {"name": "alpha-workstation"}}),
        encoding="utf-8",
    )
    h_named = query_health(str(tmp_path / "missing.db"), "unix_acct")
    assert h_named["machine_name"] == "alpha-workstation"

    # 2. No premature active class on Graph tab/section in static HTML (kills boot flash)
    html = WEB_HTML_PATH.read_text(encoding="utf-8")
    assert '<button class="nav-tab active" id="nav-graph"' not in html
    assert '<section id="view-graph" class="view-section graph-view active"' not in html

    # 3. Node VM checks: topbar machine_name, throttled silent auto-ping on Ask, rich safe markdown
    res = _run_node(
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
    this.attributes = {};
    this.dataset = {};
    this.style = {};
    this.className = '';
    this.hidden = false;
    this.disabled = false;
    this.href = '';
    this.target = '';
    this.rel = '';
    this.classList = {
      contains: n => this.className.split(/\s+/).includes(n),
      add: n => { this.className = [...new Set([...this.className.split(/\s+/).filter(Boolean), n])].join(' '); },
      remove: n => { this.className = this.className.split(/\s+/).filter(v => v !== n).join(' '); },
      toggle: (n, f) => { const on = f === undefined ? !this.classList.contains(n) : !!f; this.classList[on ? 'add' : 'remove'](n); return on; },
    };
  }
  get textContent() { return this.nodeType === 3 ? this.nodeValue : this.childNodes.map(c => c.textContent).join(''); }
  set textContent(v) { this.childNodes = []; if (v !== '' && v != null) this.appendChild(new MiniNode('#text', String(v))); }
  appendChild(c) { this.childNodes.push(c); return c; }
  setAttribute(k, v) { this.attributes[k] = String(v); if (k === 'id') this.id = String(v); }
  addEventListener() {}
  querySelectorAll(tag) {
    const out = [];
    const want = tag.toUpperCase();
    const walk = n => {
      for (const c of n.childNodes) {
        if (c.nodeType === 1) {
          if (c.tagName === want) out.push(c);
          walk(c);
        }
      }
    };
    walk(this);
    return out;
  }
  querySelector(tag) { return this.querySelectorAll(tag)[0] || null; }
}

const byId = new Map();
const getById = id => {
  if (!byId.has(id)) { const n = new MiniNode('div'); n.id = id; byId.set(id, n); }
  return byId.get(id);
};
getById('timeline-canvas').getContext = () => ({ setTransform(){}, clearRect(){}, beginPath(){}, moveTo(){}, lineTo(){}, stroke(){}, fillText(){}, fillRect(){}, strokeRect(){} });
getById('ask-ping-btn').textContent = 'Ping';

let pingCount = 0;
let pingBtnDisabledDuringSilent = false;

const fetchMock = async (url, opts = {}) => {
  if (url === '/api/health') {
    return { ok: true, status: 200, json: async () => ({ db_present: true, user_id: 'unix_acct', machine_name: 'alpha-workstation' }) };
  }
  if (url === '/api/peers/ping' && opts.method === 'POST') {
    pingCount += 1;
    pingBtnDisabledDuringSilent = getById('ask-ping-btn').disabled;
    return { ok: true, status: 200, json: async () => ({ ok: true, peers: [{ name: 'peer-b', awake: true, rtt_ms: 11 }] }) };
  }
  return { ok: true, status: 200, json: async () => ({ ok: true, threads: [], spaces: [] }) };
};

const ctx = vm.createContext({
  window: { devicePixelRatio: 1, addEventListener(){}, matchMedia: () => ({ matches: false }), location: { pathname: '/', search: '', hash: '' } },
  document: {
    documentElement: new MiniNode('html'), body: new MiniNode('body'),
    createElement: tag => new MiniNode(tag), createTextNode: txt => new MiniNode('#text', txt),
    getElementById: getById, querySelector: s => s.startsWith('#') ? getById(s.slice(1)) : null, querySelectorAll: () => [],
  },
  history: { replaceState(){} },
  fetch: fetchMock, CSS: { escape: s => s }, AbortController, URL,
  localStorage: { getItem: () => null, setItem(){}, removeItem(){} },
  performance: { now: () => 1000 },
  setTimeout: () => 1, clearTimeout(){}, setInterval: () => 1, clearInterval(){},
  requestAnimationFrame: () => 1, getComputedStyle: () => ({ getPropertyValue: () => '' }),
});
vm.runInContext(script, ctx);

(async () => {
  // Health uses machine_name (not user_id)
  await vm.runInContext('loadHealth()', ctx);
  const machineLabel = getById('machine-name').textContent;

  // Entering Ask auto-pings silently once and throttles repeat entries within 30s
  vm.runInContext(`
    S.peersLoaded = true;
    S.threadsLoaded = true;
    S.peers = [{ name: "peer-b", pubkey: "aa".repeat(32), can_ask: true, liveness: "asleep" }];
    setSection("ask", { updateHash: false });
  `, ctx);
  await new Promise(r => setImmediate(r));
  vm.runInContext('setSection("pages", { updateHash: false, skipLoad: true }); setSection("ask", { updateHash: false });', ctx);
  await new Promise(r => setImmediate(r));
  const peerAwakeAfterAutoPing = vm.runInContext('S.peers[0].awake', ctx);

  // Rich safe inline + block markdown (zero innerHTML, zero XSS, zero literal backticks)
  const box = new MiniNode('div');
  ctx.__mdBox = box;
  vm.runInContext(
    'renderSafeMarkdown(__mdBox, "Check *italic* and **`cmd_name`** and [Docs](https://example.com/guide) and [Bad](javascript:alert(1)) <img src=x onerror=evil>\\n\\n> Quoted *insight*\\n\\n---\\n\\nDone")',
    ctx
  );
  const emTexts = box.querySelectorAll('em').map(n => n.textContent);
  const strongCodeTexts = box.querySelectorAll('strong').map(s => s.querySelectorAll('code').map(c => c.textContent));
  const links = box.querySelectorAll('a').map(a => ({ href: a.href, rel: a.rel, target: a.target, text: a.textContent }));
  const blockquotes = box.querySelectorAll('blockquote').map(b => b.textContent);
  const hrCount = box.querySelectorAll('hr').length;
  const imgCount = box.querySelectorAll('img').length;
  const hasBackticksInStrong = box.querySelectorAll('strong').some(s => s.textContent.includes('`'));

  console.log(JSON.stringify({
    machineLabel,
    pingCount,
    pingBtnDisabledDuringSilent,
    peerAwakeAfterAutoPing,
    emTexts,
    strongCodeTexts,
    links,
    blockquotes,
    hrCount,
    imgCount,
    hasBackticksInStrong,
    fullText: box.textContent,
  }));
})().catch(e => { console.error(e); process.exit(1); });
"""
    )
    assert res["machineLabel"] == "alpha-workstation"
    assert res["pingCount"] == 1
    assert res["pingBtnDisabledDuringSilent"] is False
    assert res["peerAwakeAfterAutoPing"] is True
    assert res["emTexts"] == ["italic", "insight"]
    assert res["strongCodeTexts"] == [["cmd_name"]]
    assert res["hasBackticksInStrong"] is False
    assert res["links"] == [
        {
            "href": "https://example.com/guide",
            "rel": "noopener noreferrer",
            "target": "_blank",
            "text": "Docs",
        }
    ]
    assert res["blockquotes"] == ["Quoted insight"]
    assert res["hrCount"] == 1
    assert res["imgCount"] == 0
    assert "[Bad](javascript:alert(1))" in res["fullText"]
    assert "<img src=x onerror=evil>" in res["fullText"]
