"""Tests for live E2EE push of completed worker results to phone and standalone PWA self-update."""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from nostr_sdk import Event

from syke.daemon.daemon import SykeDaemon
from syke.net.devices import (
    ensure_owner_host_initialized,
    load_devices_state,
    load_or_create_device_identity,
    register_paired_peer,
    revoke_device,
    save_devices_state,
    sign_device_cert,
)
from syke.net.keys import load_or_create_owner_identity
from syke.net.outbox import NetOutboxDB
from syke.net.protocol import (
    ValidatedEnvelope,
    build_a2a_task_request,
    build_envelope,
    build_thread_sync_req,
    unwrap_gift_wrap,
    wrap_envelope,
)
from syke.net.sync import (
    execute_remote_ask_job,
    process_gift_wrap_batch,
    push_thread_sync_to_remotes,
    set_thread_manager,
)
from syke.runtime.threads import ThreadManager, WebEventBus
from syke.runtime.workers import WorkerRecord
from syke.spaces import add_space

REPO_ROOT = Path(__file__).resolve().parents[1]
VIEWER_DIR = REPO_ROOT / "viewer"
ASSETS_DIR = REPO_ROOT / "syke" / "viewer_assets"
DEPLOY_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "deploy-viewer.yml"


def _find_node() -> str | None:
    syke_node = Path.home() / ".syke" / "bin" / "node"
    if syke_node.is_file():
        return str(syke_node)
    return shutil.which("node")


def _run_node_module(script: str) -> dict[str, Any]:
    node_bin = _find_node()
    if not node_bin:
        pytest.skip("node binary not available")
    res = subprocess.run(
        [node_bin, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"Node script failed:\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}"
    return json.loads(res.stdout.strip())


@pytest.fixture(autouse=True)
def _reset_global_tm():
    set_thread_manager(None)
    try:
        yield
    finally:
        set_thread_manager(None)


def _setup_host_and_two_phones(tmp_path: Path) -> dict[str, Any]:
    home_host = tmp_path / "host"
    home_phone_a = tmp_path / "phone_a"
    home_phone_b = tmp_path / "phone_b"

    ensure_owner_host_initialized(home=home_host)
    owner = load_or_create_owner_identity(home=home_host)
    dev_host = load_or_create_device_identity(home=home_host, device_name="workstation")
    dev_phone_a = load_or_create_device_identity(home=home_phone_a, device_name="Phone A")
    dev_phone_b = load_or_create_device_identity(home=home_phone_b, device_name="Phone B")

    host_state = load_devices_state(home=home_host)
    host_state["this_device"]["name"] = "workstation"
    save_devices_state(host_state, home=home_host)

    cert_a = sign_device_cert(
        owner,
        device_pubkey_hex=dev_phone_a.pubkey_hex,
        device_name="Phone A",
        device_os="browser",
    )
    cert_b = sign_device_cert(
        owner,
        device_pubkey_hex=dev_phone_b.pubkey_hex,
        device_name="Phone B",
        device_os="browser",
    )
    register_paired_peer(
        peer_pubkey=dev_phone_a.pubkey_hex,
        peer_name="Phone A",
        peer_os="browser",
        cert_json=cert_a,
        home=home_host,
    )
    register_paired_peer(
        peer_pubkey=dev_phone_b.pubkey_hex,
        peer_name="Phone B",
        peer_os="browser",
        cert_json=cert_b,
        home=home_host,
    )
    return {
        "home_host": home_host,
        "dev_host": dev_host,
        "dev_phone_a": dev_phone_a,
        "dev_phone_b": dev_phone_b,
        "cert_a": cert_a,
        "cert_b": cert_b,
    }


# ── 1. ThreadManager remote_pubkeys_json Migration, Persistence & Dedup ──────


def test_thread_manager_remote_subscribers_migration_persistence_and_cap(tmp_path: Path) -> None:
    """Legacy threads.sqlite migrates idempotently; subscribers lowercase, dedup, persist & cap."""
    db_path = tmp_path / "legacy_threads.sqlite"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE threads (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL DEFAULT '',
            space_id TEXT NOT NULL DEFAULT '',
            session_file TEXT NOT NULL DEFAULT '',
            target_kind TEXT NOT NULL DEFAULT 'local',
            target_peer TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'idle',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            last_preview TEXT NOT NULL DEFAULT '',
            archived INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute(
        "INSERT INTO threads (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
        ("thr-legacy", "Legacy Chat", 100.0, 100.0),
    )
    conn.commit()
    conn.close()

    # Double init verifies idempotent ALTER TABLE migration
    tm = ThreadManager(db_path)
    tm_again = ThreadManager(db_path)
    assert tm_again.get_remote_subscribers("thr-legacy") == []

    # Lowercases, strips whitespace, ignores blank/space-containing junk, deduplicates
    pk_a = "AA" * 32
    pk_b = "BB" * 32
    assert tm.record_remote_subscriber("thr-legacy", f"  {pk_a}  ") == [pk_a.lower()]
    assert tm.record_remote_subscriber("thr-legacy", pk_b) == [pk_a.lower(), pk_b.lower()]
    assert tm.record_remote_subscriber("thr-legacy", pk_a.lower()) == [pk_b.lower(), pk_a.lower()]
    assert tm.record_remote_subscriber("thr-legacy", "   ") == [pk_b.lower(), pk_a.lower()]
    assert tm.record_remote_subscriber("thr-legacy", "bad pubkey with spaces") == [
        pk_b.lower(),
        pk_a.lower(),
    ]
    assert tm.record_remote_subscriber("thr-missing", pk_a) == []

    # Cap at 16 most-recent pubkeys and verify durability across reopen
    for idx in range(20):
        tm.record_remote_subscriber("thr-legacy", f"{idx:064x}")
    subs = ThreadManager(db_path).get_remote_subscribers("thr-legacy")
    assert len(subs) == 16
    assert subs[0] == f"{4:064x}"
    assert subs[-1] == f"{19:064x}"


# ── 2. Subscriber Capture & push_thread_sync_to_remotes Security Wall ────────


def test_push_thread_sync_to_remotes_active_revoked_and_local_only_wall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """push_thread_sync_to_remotes sends to active peers, drops revoked peers, refuses local_only."""
    env = _setup_host_and_two_phones(tmp_path)
    home_host: Path = env["home_host"]
    dev_host = env["dev_host"]
    dev_phone_a = env["dev_phone_a"]
    dev_phone_b = env["dev_phone_b"]
    cert_a: str = env["cert_a"]
    cert_b: str = env["cert_b"]

    tm = ThreadManager(tmp_path / "threads.sqlite")
    set_thread_manager(tm)

    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()
    add_space("vault", [str(vault_dir)], name="Vault", local_only=True, home=home_host)

    # 1. Remote ask records Phone A as subscriber automatically
    monkeypatch.setattr(
        "syke.net.sync._run_local_sidekick_ask",
        lambda **kwargs: {"ok": True, "answer": "Started background check.", "metadata": {}},
    )
    ask_env = ValidatedEnvelope(
        sender_pubkey=dev_phone_a.pubkey_hex,
        sender_name="Phone A",
        envelope_id="env-sub-ask-1",
        msg_type="task/request",
        wire_type="task/request",
        proto="syke.protocol.v2",
        sent_at=int(time.time()),
        ttl_s=600,
        hop_count=1,
        visited_pubkeys=(),
        payload=build_a2a_task_request(
            task_id="ask-sub-1",
            question="Check remote node",
            sender_name="Phone A",
            context_id="thr-push-1",
        ),
    )
    assert execute_remote_ask_job(ask_env, home=home_host, thread_manager=tm) is True
    assert tm.get_remote_subscribers("thr-push-1") == [dev_phone_a.pubkey_hex.lower()]

    # 2. thread/sync_req from Phone B ALSO subscribes Phone B on public thread, NOT on local_only!
    tm.create_thread(thread_id="thr-vault-push", title="Secret Vault", space_id="vault")
    tm.append_message("thr-vault-push", role="assistant", text="VAULT_PRIVATE_SECRET")

    sync_pub = build_envelope(
        msg_type="thread/sync_req",
        payload=build_thread_sync_req(thread_id="thr-push-1", sync_id="sync-b-pub"),
        device_cert=cert_b,
        ttl_s=300,
    )
    sync_vault = build_envelope(
        msg_type="thread/sync_req",
        payload=build_thread_sync_req(thread_id="thr-vault-push", sync_id="sync-a-vault"),
        device_cert=cert_a,
        ttl_s=300,
    )
    process_gift_wrap_batch(
        [
            wrap_envelope(dev_phone_b.keys, dev_host.pubkey_hex, sync_pub),
            wrap_envelope(dev_phone_a.keys, dev_host.pubkey_hex, sync_vault),
        ],
        home=home_host,
        handle_remote_asks=True,
        thread_manager=tm,
    )
    assert set(tm.get_remote_subscribers("thr-push-1")) == {
        dev_phone_a.pubkey_hex.lower(),
        dev_phone_b.pubkey_hex.lower(),
    }
    assert tm.get_remote_subscribers("thr-vault-push") == []

    # Even if someone manually injected a subscriber onto the local_only thread, push MUST refuse!
    tm.record_remote_subscriber("thr-vault-push", dev_phone_a.pubkey_hex)
    before_vault = len(NetOutboxDB(home=home_host).pending_outbox())
    pokes: list[int] = []
    assert (
        push_thread_sync_to_remotes(
            "thr-vault-push",
            home=home_host,
            thread_manager=tm,
            on_outbox_ready=lambda: pokes.append(1),
        )
        == 0
    )
    assert len(NetOutboxDB(home=home_host).pending_outbox()) == before_vault
    assert pokes == []

    # 3. Revoke Phone B and inject an unknown unpaired pubkey -> push ONLY goes to active Phone A!
    revoke_device(dev_phone_b.pubkey_hex, home=home_host)
    tm.record_remote_subscriber("thr-push-1", "f" * 64)

    tm.upsert_worker(
        {
            "worker_id": "wrk-live-7",
            "thread_id": "thr-push-1",
            "kind": "peer",
            "label": "Asking peer-node",
            "target_peer": "peer-node",
            "status": "completed",
            "status_message": "Checked peer-node",
            "summary": "Disk usage is 42%.",
        }
    )
    tm.append_message(
        "thr-push-1",
        role="assistant",
        text="Disk usage is 42%.",
        status="completed",
        target_machine="peer-node",
        worker_meta={"worker_id": "wrk-live-7", "kind": "peer"},
    )

    outbox = NetOutboxDB(home=home_host)
    before_ids = {r["id"] for r in outbox.pending_outbox()}

    sent_count = push_thread_sync_to_remotes(
        "thr-push-1",
        home=home_host,
        thread_manager=tm,
        on_outbox_ready=lambda: pokes.append(1),
        include_threads_list=True,
    )
    assert sent_count == 1
    assert len(pokes) == 1

    new_rows = [r for r in outbox.pending_outbox() if r["id"] not in before_ids]
    assert len(new_rows) == 1
    assert new_rows[0]["target_pubkey"].lower() == dev_phone_a.pubkey_hex.lower()

    _sender, raw_env = unwrap_gift_wrap(
        dev_phone_a.keys, Event.from_json(new_rows[0]["event_json"])
    )
    assert raw_env["type"] == "thread/sync_res"
    payload = raw_env["payload"]
    assert payload["ok"] is True
    assert payload["thread_id"] == "thr-push-1"
    assert payload["thread"]["id"] == "thr-push-1"
    assert any(t["id"] == "thr-push-1" for t in payload["threads"])
    assert all(t["id"] != "thr-vault-push" for t in payload["threads"])
    assert any(m["text"] == "Disk usage is 42%." for m in payload["messages"])
    assert payload["workers"][0]["worker_id"] == "wrk-live-7"
    assert payload["workers"][0]["status"] == "completed"
    assert "VAULT_PRIVATE_SECRET" not in json.dumps(payload)

    # 4. Partial push (include_threads_list=False) omits `threads` key cleanly
    before_partial = {r["id"] for r in outbox.pending_outbox()}
    assert (
        push_thread_sync_to_remotes(
            "thr-push-1",
            home=home_host,
            thread_manager=tm,
            on_outbox_ready=lambda: pokes.append(1),
            include_threads_list=False,
        )
        == 1
    )
    partial_rows = [r for r in outbox.pending_outbox() if r["id"] not in before_partial]
    assert len(partial_rows) == 1
    _s2, raw_partial = unwrap_gift_wrap(
        dev_phone_a.keys, Event.from_json(partial_rows[0]["event_json"])
    )
    assert "threads" not in raw_partial["payload"]
    assert raw_partial["payload"]["thread_id"] == "thr-push-1"
    assert raw_partial["payload"]["workers"][0]["worker_id"] == "wrk-live-7"


# ── 3. Daemon _on_worker_completed & _on_worker_update E2EE Push + Poke ─────


def test_daemon_worker_update_and_completion_push_e2ee_and_poke_net_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Daemon pushes running worker chip + completed worker answer live over E2EE and pokes net."""
    env = _setup_host_and_two_phones(tmp_path)
    home_host: Path = env["home_host"]
    dev_phone_a = env["dev_phone_a"]

    monkeypatch.setenv("HOME", str(home_host))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home_host))

    bus = WebEventBus()
    tm = ThreadManager(tmp_path / "daemon_threads.sqlite", event_bus=bus)
    tid = tm.create_thread(title="Phone background task")["id"]
    tm.record_remote_subscriber(tid, dev_phone_a.pubkey_hex)

    class _FakeNetRuntime:
        def __init__(self) -> None:
            self.pokes = 0

        def poke(self) -> None:
            self.pokes += 1

    fake_net = _FakeNetRuntime()
    daemon = SykeDaemon("tester")
    daemon._thread_manager = tm
    daemon._net_runtime = fake_net

    # 1. Worker starts -> _on_worker_update persists worker and pushes running chip (without threads list)
    daemon._on_worker_update(
        {
            "worker_id": "wrk_remote_1",
            "thread_id": tid,
            "kind": "peer",
            "label": "Asking peer-box",
            "target_peer": "peer-box",
            "status": "running",
            "status_message": "Asking peer-box…",
            "summary": "",
            "error": "",
        }
    )
    assert fake_net.pokes == 1

    outbox = NetOutboxDB(home=home_host)
    start_rows = outbox.pending_outbox()
    assert len(start_rows) == 1
    _s0, start_env = unwrap_gift_wrap(
        dev_phone_a.keys, Event.from_json(start_rows[0]["event_json"])
    )
    assert start_env["type"] == "thread/sync_res"
    assert "threads" not in start_env["payload"]
    assert start_env["payload"]["workers"][0]["worker_id"] == "wrk_remote_1"
    assert start_env["payload"]["workers"][0]["status"] == "running"

    # 2. Worker finishes -> _on_worker_update updates worker row, _on_worker_completed appends message
    #    and pushes complete thread/sync_res + pokes _net_runtime!
    rec = WorkerRecord(
        worker_id="wrk_remote_1",
        thread_id=tid,
        kind="peer",
        label="Asking peer-box",
        task="Check service status",
        target_peer="peer-box",
        status="completed",
        status_message="Checked peer-box",
        summary="peer-box reports all services green.",
    )
    daemon._on_worker_update(rec.to_public_dict())
    before_done = {r["id"] for r in outbox.pending_outbox()}
    daemon._on_worker_completed(rec)

    assert fake_net.pokes == 2
    done_rows = [r for r in outbox.pending_outbox() if r["id"] not in before_done]
    assert len(done_rows) == 1
    _s1, done_env = unwrap_gift_wrap(dev_phone_a.keys, Event.from_json(done_rows[0]["event_json"]))
    assert done_env["type"] == "thread/sync_res"
    payload = done_env["payload"]
    assert payload["thread_id"] == tid
    assert isinstance(payload["threads"], list) and any(t["id"] == tid for t in payload["threads"])
    assert any(m["text"] == "peer-box reports all services green." for m in payload["messages"])
    assert payload["workers"][0]["status"] == "completed"

    # 3. Fail-open: if push raises an error, _on_worker_completed STILL persists local message!
    def _boom(*args: Any, **kwargs: Any) -> int:
        del args, kwargs
        raise RuntimeError("simulated relay outbox failure")

    monkeypatch.setattr("syke.net.sync.push_thread_sync_to_remotes", _boom)
    rec2 = WorkerRecord(
        worker_id="wrk_remote_2",
        thread_id=tid,
        kind="local",
        label="Local check",
        task="Run local check",
        status="completed",
        status_message="Done",
        summary="Local summary still saved.",
    )
    daemon._on_worker_completed(rec2)
    assert any(m["text"] == "Local summary still saved." for m in tm.get_messages(tid))


# ── 4. mergeRemoteThreadSync Partial Push Guard (Node) ──────────────────────


def test_merge_remote_thread_sync_preserves_remote_threads_when_omitted() -> None:
    """Partial thread/sync_res push omitting `threads` MUST preserve existing bucket.remoteThreads."""
    peer_js_path = str(VIEWER_DIR / "peer_client.js")
    out = _run_node_module(
        f"""
        import {{
          createEmptyThread,
          mergeRemoteThreadSync,
          threadKeyForPeer,
        }} from {json.dumps(peer_js_path)};

        const peerPk = "a".repeat(64);
        const key = threadKeyForPeer(peerPk);
        const state = {{
          version: 2,
          activeKey: key,
          threads: {{
            auto: createEmptyThread(null, () => "thr-auto"),
            [key]: {{
              threadId: "thr-main",
              stickyPeerPubkey: peerPk,
              messages: [
                {{ id: "req-1-u", role: "user", threadId: "thr-main", reqId: "req-1", text: "Ask peer", ts: 100 }},
              ],
              remoteThreads: [
                {{ id: "thr-main", title: "Main chat", status: "idle", updated_at: 100 }},
                {{ id: "thr-older", title: "Older chat", status: "idle", updated_at: 80 }},
              ],
              remoteWorkers: [],
              updatedAt: 100,
            }},
          }},
        }};

        // Partial push: NO `threads` array, only `workers` + synced thread messages (after_seq=0)
        const resPartial = mergeRemoteThreadSync(state, peerPk, "workstation", {{
          ok: true,
          machine: "workstation",
          thread_id: "thr-main",
          messages: [
            {{ id: "m-user-1", thread_id: "thr-main", seq: 1, role: "user", text: "Ask peer", job_id: "req-1", created_at: 100 }},
            {{ id: "m-wrk-1", thread_id: "thr-main", seq: 2, role: "assistant", text: "Worker finished.", status: "completed", target_machine: "peer-box", created_at: 110 }},
          ],
          workers: [
            {{ worker_id: "wrk_1", thread_id: "thr-main", kind: "peer", label: "Asking peer-box", status: "completed", status_message: "Done" }},
          ],
        }});

        const afterPartialRemoteIds = state.threads[key].remoteThreads.map((t) => t.id);
        const afterPartialWorkers = state.threads[key].remoteWorkers.map((w) => [w.worker_id, w.status]);
        const afterPartialTexts = state.threads[key].messages.map((m) => m.text);

        // Full push WITH `threads` array DOES update remoteThreads
        const resFull = mergeRemoteThreadSync(state, peerPk, "workstation", {{
          ok: true,
          machine: "workstation",
          thread_id: "thr-main",
          threads: [
            {{ id: "thr-main", title: "Main chat", status: "idle", updated_at: 110 }},
            {{ id: "thr-older", title: "Older chat", status: "idle", updated_at: 80 }},
            {{ id: "thr-new", title: "Third chat", status: "idle", updated_at: 111 }},
          ],
          messages: [],
          workers: [],
        }});

        console.log(JSON.stringify({{
          resPartial,
          afterPartialRemoteIds,
          afterPartialWorkers,
          afterPartialTexts,
          resFullChanged: resFull.changed,
          afterFullRemoteIds: state.threads[key].remoteThreads.map((t) => t.id),
        }}));
        """
    )

    assert out["resPartial"]["changed"] is True
    assert out["afterPartialRemoteIds"] == ["thr-main", "thr-older"]
    assert out["afterPartialWorkers"] == [["wrk_1", "completed"]]
    assert out["afterPartialTexts"] == ["Ask peer", "Worker finished."]
    assert out["resFullChanged"] is True
    assert out["afterFullRemoteIds"] == ["thr-main", "thr-older", "thr-new"]


# ── 5. Standalone PWA Self-Update, 1-Tap Reload & Deploy Workflow Stamping ──


def test_pwa_self_update_reload_controls_and_deploy_workflow_stamping(tmp_path: Path) -> None:
    """Verify cache:no-store version.json check, visibilitychange update, reload UI & CI stamps."""
    html = (VIEWER_DIR / "index.html").read_text(encoding="utf-8")
    app_js = (VIEWER_DIR / "app.js").read_text(encoding="utf-8")
    peer_js = (VIEWER_DIR / "peer_client.js").read_text(encoding="utf-8")
    wf = DEPLOY_WORKFLOW_PATH.read_text(encoding="utf-8")

    # 1. Byte-for-byte mirror parity & zero innerHTML
    for fname in ("index.html", "app.js", "peer_client.js"):
        assert (VIEWER_DIR / fname).read_bytes() == (ASSETS_DIR / fname).read_bytes()
    for js_src in (app_js, peer_js):
        assert ".innerHTML" not in js_src
        assert ".outerHTML" not in js_src
        assert "insertAdjacentHTML" not in js_src
        assert "document.write(" not in js_src

    # 2. UI elements present in viewer/index.html (calm, hidden pills + 1-tap reload buttons)
    assert 'id="pwaReloadBtn"' in html
    assert 'id="pagesReloadBtn"' in html
    assert 'id="askReloadBtn"' in html
    assert 'id="appUpdatePill"' in html
    assert 'id="pagesUpdatePill"' in html
    assert 'id="askUpdatePill"' in html
    assert "Update · Reload" in html
    assert "↻" in html
    # Git source viewer/index.html stays clean without stamped ?v= or syke-build meta
    assert '<script type="module" src="./app.js"></script>' in html
    assert 'from "./peer_client.js";' in app_js
    assert 'name="syke-build"' not in html

    # 3. app.js wires cache: "no-store", visibilitychange, forceCacheBustedReload & boot strip
    assert 'cache: "no-store"' in app_js
    assert "./version.json?t=" in app_js
    assert "function stripCacheBusterFromUrl()" in app_js
    assert "function forceCacheBustedReload(" in app_js
    assert "async function checkForAppUpdate(" in app_js
    assert "checkForAppUpdate({ allowAutoReload: true })" in app_js
    assert 'document.addEventListener("visibilitychange"' in app_js
    assert 'meta[name="syke-build"]' in app_js

    # 4. Real Node behavioral test of stripCacheBusterFromUrl, forceCacheBustedReload & checkForAppUpdate
    strip_fn = re.search(r"function stripCacheBusterFromUrl\(\)\s*\{.*?\n\}", app_js, re.S)
    reload_fn = re.search(r'function forceCacheBustedReload\(tag = ""\)\s*\{.*?\n\}', app_js, re.S)
    idle_fn = re.search(r"function isAppIdleForAutoReload\(\)\s*\{.*?\n\}", app_js, re.S)
    check_fn = re.search(
        r"async function checkForAppUpdate\(\{ allowAutoReload = false, force = false \} = \{\}\)\s*\{.*?\n\}",
        app_js,
        re.S,
    )
    assert strip_fn and reload_fn and idle_fn and check_fn

    out = _run_node_module(
        f"""
        const AUTO_RELOAD_SHA_KEY = "syke_auto_reload_sha";
        const UPDATE_CHECK_MIN_INTERVAL_MS = 60_000;
        let bootBuildSha = "";
        let availableUpdateSha = "";
        let lastUpdateCheckMs = 0;
        let updateCheckInFlight = false;
        let appMode = "paired";
        let activePairAbortController = null;
        let qrStream = null;
        let workingTurn = false;
        let askInput = {{ value: "" }};
        let pairCodeInput = {{ value: "" }};
        const pillShown = [];
        const replacedHistory = [];
        const replacedLoc = [];
        const fetchCalls = [];
        const sess = new Map();

        globalThis.sessionStorage = {{
          getItem(k) {{ return sess.has(k) ? sess.get(k) : null; }},
          setItem(k, v) {{ sess.set(k, String(v)); }},
        }};
        function alreadyAutoReloadedForSha(sha) {{
          return Boolean(sha && sessionStorage.getItem(AUTO_RELOAD_SHA_KEY) === sha);
        }}
        function markAutoReloadedForSha(sha) {{
          if (sha) sessionStorage.setItem(AUTO_RELOAD_SHA_KEY, sha);
        }}
        function anyThreadHasWorkingTurn() {{ return workingTurn; }}
        function applyBuildShaDisplay(sha) {{ bootBuildSha = sha; }}
        function showAppUpdatePills(sha) {{ pillShown.push(sha); }}
        function replaceHashSilently(nextUrl) {{ replacedHistory.push(nextUrl); }}

        {strip_fn.group(0)}
        {reload_fn.group(0)}
        {idle_fn.group(0)}
        {check_fn.group(0)}

        // A. stripCacheBusterFromUrl strips _v while preserving #page=... and ?p=...
        globalThis.window = {{
          location: {{
            href: "https://view.mysyke.com/?_v=deadbeef#page=abc123def456",
            pathname: "/",
            hash: "#page=abc123def456",
            replace(u) {{ replacedLoc.push(u); }},
          }},
        }};
        const stripped1 = stripCacheBusterFromUrl();

        globalThis.window.location.href = "https://view.mysyke.com/?p=sp2_tok&_v=12345#page=feedbeef0000";
        const stripped2 = stripCacheBusterFromUrl();

        // B. forceCacheBustedReload sets ?_v=<tag> and preserves #hash
        globalThis.window.location.href = "https://view.mysyke.com/#page=abc123def456";
        globalThis.window.location.hash = "#page=abc123def456";
        forceCacheBustedReload("cafebabe");

        // C. checkForAppUpdate: seed bootBuildSha -> busy reveals pill -> idle auto-reloads once -> loop guard reveals pill
        let remoteShaToServe = "1111111122222222333333334444444455555555";
        globalThis.fetch = async (url, opts) => {{
          fetchCalls.push({{ url: String(url), cache: opts && opts.cache }});
          return {{ ok: true, json: async () => ({{ sha: remoteShaToServe }}) }};
        }};

        // Initial seed (bootBuildSha empty -> does NOT reload)
        const seeded = await checkForAppUpdate({{ allowAutoReload: true, force: true }});
        // Within 60s throttle -> skipped!
        const throttled = await checkForAppUpdate({{ allowAutoReload: true }});

        // Advance past 60s, deploy new SHA, composer non-empty -> reveals pill, does NOT auto-reload
        remoteShaToServe = "aaaaaaaa99999999888888887777777766666666";
        lastUpdateCheckMs = Date.now() - 120_000;
        askInput.value = "drafting message";
        const busyResult = await checkForAppUpdate({{ allowAutoReload: true }});

        // Working turn active -> still reveals pill, does NOT auto-reload
        askInput.value = "";
        workingTurn = true;
        lastUpdateCheckMs = Date.now() - 120_000;
        const workingResult = await checkForAppUpdate({{ allowAutoReload: true }});

        // Idle -> auto-reloads with ?_v=aaaaaaaa preserving #page=abc123def456!
        workingTurn = false;
        lastUpdateCheckMs = Date.now() - 120_000;
        const idleResult = await checkForAppUpdate({{ allowAutoReload: true }});

        // Second check for SAME remote SHA -> loop guard blocks repeat reload and shows pill instead!
        lastUpdateCheckMs = Date.now() - 120_000;
        const loopGuardResult = await checkForAppUpdate({{ allowAutoReload: true }});

        console.log(JSON.stringify({{
          stripped1,
          stripped2,
          replacedHistory,
          replacedLoc,
          fetchCalls,
          seeded,
          throttled,
          busyResult,
          workingResult,
          idleResult,
          loopGuardResult,
          pillShownCount: pillShown.length,
        }}));
        """
    )

    assert out["stripped1"] is True
    assert out["stripped2"] is True
    assert out["replacedHistory"] == [
        "/#page=abc123def456",
        "/?p=sp2_tok#page=feedbeef0000",
    ]
    assert out["replacedLoc"] == [
        "https://view.mysyke.com/?_v=cafebabe#page=abc123def456",
        "https://view.mysyke.com/?_v=aaaaaaaa#page=abc123def456",
    ]
    assert len(out["fetchCalls"]) == 5
    assert all(
        c["url"].startswith("./version.json?t=") and c["cache"] == "no-store"
        for c in out["fetchCalls"]
    )
    assert out["seeded"] is False
    assert out["throttled"] is False
    assert out["busyResult"] is True
    assert out["workingResult"] is True
    assert out["idleResult"] is True
    assert out["loopGuardResult"] is True
    # 3 pill reveals: busy composer, working turn, and post-reload loop guard
    assert out["pillShownCount"] == 3

    # 5. Deploy workflow stamps ?v=<short_sha> on ./app.js & ./peer_client.js and <meta name="syke-build">
    assert "?v={short_sha}" in wf
    assert 'name="syke-build"' in wf
    assert 'from "./peer_client.js?v={short_sha}";' in wf
    assert '<script type="module" src="./app.js?v={short_sha}"></script>' in wf

    # Execute the exact embedded python stamp script from deploy-viewer.yml against a temp copy!
    py_block = re.search(r"python3 - .*?<<'PY'\n(.*?)\n\s+PY", wf, re.S)
    assert py_block is not None
    raw_lines = py_block.group(1).splitlines()
    non_empty = [ln for ln in raw_lines if ln.strip()]
    indent = min(len(ln) - len(ln.lstrip(" ")) for ln in non_empty)
    stamp_code = "\n".join(ln[indent:] for ln in raw_lines)

    stage_viewer = tmp_path / "viewer"
    stage_viewer.mkdir()
    shutil.copyfile(VIEWER_DIR / "index.html", stage_viewer / "index.html")
    shutil.copyfile(VIEWER_DIR / "app.js", stage_viewer / "app.js")

    full_sha = "abcdef0123456789abcdef0123456789abcdef01"
    short_sha = full_sha[:8]
    stamp_res = subprocess.run(
        ["python3", "-c", stamp_code, full_sha, short_sha],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert stamp_res.returncode == 0, stamp_res.stderr
    stamped_html = (stage_viewer / "index.html").read_text(encoding="utf-8")
    stamped_app = (stage_viewer / "app.js").read_text(encoding="utf-8")
    assert f'<meta name="syke-build" content="{full_sha}" />' in stamped_html
    assert f'<script type="module" src="./app.js?v={short_sha}"></script>' in stamped_html
    assert f'from "./peer_client.js?v={short_sha}";' in stamped_app
