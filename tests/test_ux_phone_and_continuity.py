"""Tests for Phone & Cross-Device UX continuity (C1, C2, C3, C4, C5, C8 & PWA polish)."""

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
from nostr_sdk import Event

from syke.net.devices import (
    ensure_owner_host_initialized,
    load_devices_state,
    load_or_create_device_identity,
    register_paired_peer,
    save_devices_state,
    sign_device_cert,
)
from syke.net.keys import NetworkConfig, load_or_create_owner_identity, save_network_config
from syke.net.outbox import NetOutboxDB
from syke.net.pairing import create_pairing_invite
from syke.net.protocol import (
    ValidatedEnvelope,
    build_a2a_task_request,
    build_a2a_task_steer,
    build_envelope,
    build_thread_sync_req,
    unwrap_gift_wrap,
    wrap_envelope,
)
from syke.net.sync import (
    execute_remote_ask_job,
    process_gift_wrap_batch,
    set_thread_manager,
)
from syke.runtime.threads import ThreadManager
from syke.spaces import add_space

REPO_ROOT = Path(__file__).resolve().parents[1]
VIEWER_DIR = REPO_ROOT / "viewer"
ASSETS_DIR = REPO_ROOT / "syke" / "viewer_assets"


def _find_node() -> str | None:
    syke_node = Path.home() / ".syke" / "bin" / "node"
    if syke_node.is_file():
        return str(syke_node)
    return shutil.which("node")


def _run_node_module(script: str, stdin_payload: dict[str, Any] | None = None) -> dict[str, Any]:
    node_bin = _find_node()
    if not node_bin:
        pytest.skip("node binary not available")
    res = subprocess.run(
        [node_bin, "--input-type=module", "-e", script],
        input=json.dumps(stdin_payload) if stdin_payload is not None else None,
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


def _setup_host_and_phone(tmp_path: Path) -> tuple[Path, Path, Any, Any, str]:
    home_host = tmp_path / "host"
    home_phone = tmp_path / "phone"

    ensure_owner_host_initialized(home=home_host)
    owner = load_or_create_owner_identity(home=home_host)
    dev_host = load_or_create_device_identity(home=home_host, device_name="workstation")
    dev_phone = load_or_create_device_identity(home=home_phone, device_name="iPhone")

    host_state = load_devices_state(home=home_host)
    host_state["this_device"]["name"] = "workstation"
    save_devices_state(host_state, home=home_host)

    cert_phone = sign_device_cert(
        owner,
        device_pubkey_hex=dev_phone.pubkey_hex,
        device_name="iPhone",
        device_os="browser",
    )
    register_paired_peer(
        peer_pubkey=dev_phone.pubkey_hex,
        peer_name="iPhone",
        peer_os="browser",
        cert_json=cert_phone,
        home=home_host,
    )
    return home_host, home_phone, dev_host, dev_phone, cert_phone


# ── C1: Mid-Flight Steered Message Chronology ─────────────────────────────────


def test_c1_steer_chronology_in_app_and_peer_client() -> None:
    """Mid-flight steer inserts BEFORE activeWorking; mergeRemoteThreadSync preserves order & meta."""
    app_js = (VIEWER_DIR / "app.js").read_text(encoding="utf-8")
    assert "const activeIdx = thread.messages.indexOf(activeWorking);" in app_js
    assert "thread.messages.splice(activeIdx, 0, steerMsg);" in app_js
    assert "relocateMessagesAfterSykeTurn(" in app_js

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

        // 1. Server returns Q1(seq=1), Steer1(seq=2, meta.steered=true), A1(seq=3)
        const state1 = {{
          version: 2,
          activeKey: key,
          threads: {{
            auto: createEmptyThread(null, () => "thr-auto"),
            [key]: {{
              threadId: "thr-c1",
              stickyPeerPubkey: peerPk,
              messages: [
                {{ id: "req-1-u", role: "user", threadId: "thr-c1", reqId: "req-1", text: "Check logs", ts: 100 }},
                {{ id: "st-1-u", role: "user", threadId: "thr-c1", reqId: "req-1", steerId: "st-1", text: "Only today", steered: true, steerAcked: false, ts: 101 }},
                {{ id: "req-1", role: "syke", threadId: "thr-c1", targetPubkey: peerPk, status: "working", ts: 100 }},
              ],
              remoteThreads: [],
              updatedAt: 101,
            }},
          }},
        }};

        mergeRemoteThreadSync(state1, peerPk, "workstation", {{
          ok: true,
          machine: "workstation",
          thread_id: "thr-c1",
          threads: [{{ id: "thr-c1", title: "Check logs", status: "idle", updated_at: 105 }}],
          messages: [
            {{ id: "m1", thread_id: "thr-c1", seq: 1, role: "user", text: "Check logs", job_id: "req-1", created_at: 100 }},
            {{ id: "m2", thread_id: "thr-c1", seq: 2, role: "user", text: "Only today", job_id: "req-1", meta: {{ steered: true, mode: "steer" }}, created_at: 101 }},
            {{ id: "m3", thread_id: "thr-c1", seq: 3, role: "assistant", text: "Today's logs are clean.", status: "completed", job_id: "req-1", created_at: 105 }},
          ],
        }});

        // 2. Legacy meta.steer=true also recognized, and unsynced mid-flight steer stays before working reply
        const state2 = {{
          version: 2,
          activeKey: key,
          threads: {{
            auto: createEmptyThread(null, () => "thr-auto"),
            [key]: {{
              threadId: "thr-c1-b",
              stickyPeerPubkey: peerPk,
              messages: [
                {{ id: "req-2-u", role: "user", threadId: "thr-c1-b", reqId: "req-2", text: "Start scan", ts: 200 }},
                {{ id: "st-local-u", role: "user", threadId: "thr-c1-b", reqId: "req-2", steerId: "st-local", text: "Skip vendor", steered: true, steerAcked: false, ts: 202 }},
                {{ id: "req-2", role: "syke", threadId: "thr-c1-b", targetPubkey: peerPk, status: "working", text: "", ts: 200 }},
              ],
              remoteThreads: [],
              updatedAt: 202,
            }},
          }},
        }};

        mergeRemoteThreadSync(state2, peerPk, "workstation", {{
          ok: true,
          machine: "workstation",
          thread_id: "thr-c1-b",
          threads: [{{ id: "thr-c1-b", title: "Start scan", status: "working", updated_at: 203 }}],
          messages: [
            {{ id: "bm1", thread_id: "thr-c1-b", seq: 1, role: "user", text: "Start scan", job_id: "req-2", created_at: 200 }},
            {{ id: "bm2", thread_id: "thr-c1-b", seq: 2, role: "user", text: "Legacy steer", job_id: "req-2", meta: {{ steer: true }}, created_at: 201 }},
            {{ id: "bm3", thread_id: "thr-c1-b", seq: 3, role: "assistant", text: "", status: "working", job_id: "req-2", created_at: 200 }},
          ],
        }});

        console.log(JSON.stringify({{
          order1: state1.threads[key].messages.map((m) => ({{
            role: m.role,
            text: m.text,
            steered: Boolean(m.steered),
            steerAcked: m.steerAcked ?? null,
            seq: m.remoteSeq || 0,
          }})),
          order2: state2.threads[key].messages.map((m) => ({{
            role: m.role,
            text: m.text,
            steered: Boolean(m.steered),
          }})),
        }}));
        """
    )

    assert out["order1"] == [
        {"role": "user", "text": "Check logs", "steered": False, "steerAcked": None, "seq": 1},
        {"role": "user", "text": "Only today", "steered": True, "steerAcked": True, "seq": 2},
        {
            "role": "syke",
            "text": "Today's logs are clean.",
            "steered": False,
            "steerAcked": None,
            "seq": 3,
        },
    ]
    # Unsynced local steer stays BEFORE working syke answer; legacy meta.steer=true recognized!
    assert [m["text"] for m in out["order2"]] == [
        "Start scan",
        "Legacy steer",
        "Skip vendor",
        "",
    ]
    assert out["order2"][1]["steered"] is True
    assert out["order2"][2]["steered"] is True
    assert out["order2"][3]["role"] == "syke"


# ── C3 & C2: Live Phone-to-Mac thread_updated SSE, steered meta, & workers sync ─


def test_c3_and_c2_live_phone_thread_updated_steered_meta_and_workers_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Phone asks & steers emit thread_updated + steered=True; thread/sync_res includes sanitized workers."""
    home_host, _home_phone, dev_host, dev_phone, cert_phone = _setup_host_and_phone(tmp_path)
    tm = ThreadManager(tmp_path / "host_threads.sqlite")
    set_thread_manager(tm)

    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()
    add_space("vault", [str(vault_dir)], name="Vault", local_only=True, home=home_host)

    sub = tm.event_bus.subscribe()
    assert sub is not None
    ev_q, _replay = sub

    started = threading.Event()
    release = threading.Event()

    class _SteerableRt:
        is_alive = True

        def steer(self, msg: str, timeout: float = 5.0) -> None:
            del msg, timeout

        def follow_up(self, msg: str, timeout: float = 5.0) -> None:
            del msg, timeout

        def abort(self) -> None:
            release.set()

    def _blocking_ask(
        *,
        question: str,
        user_id: str | None,
        hop_count: int = 1,
        visited_pubkeys: list[str] | tuple[str, ...] = (),
        on_event=None,
        cancel_event=None,
        on_runtime_ready=None,
        sender_name: str | None = None,
        context_id: str | None = None,
        home: Path | None = None,
    ) -> dict[str, Any]:
        del question, user_id, hop_count, visited_pubkeys, on_event, cancel_event
        del sender_name, context_id, home
        rt = _SteerableRt()
        assert callable(on_runtime_ready)
        on_runtime_ready(rt)
        started.set()
        release.wait(timeout=5.0)
        on_runtime_ready(None)
        return {"ok": True, "answer": "Phone turn done.", "metadata": {}}

    monkeypatch.setattr("syke.net.sync._run_local_sidekick_ask", _blocking_ask)

    ask_env = ValidatedEnvelope(
        sender_pubkey=dev_phone.pubkey_hex,
        sender_name="iPhone",
        envelope_id="env-c3-1",
        msg_type="task/request",
        wire_type="task/request",
        proto="syke.protocol.v2",
        sent_at=int(time.time()),
        ttl_s=600,
        hop_count=1,
        visited_pubkeys=(),
        payload=build_a2a_task_request(
            task_id="ask-c3-1",
            question="Summarize status from phone",
            sender_name="iPhone",
            context_id="thr-c3-live",
        ),
    )

    t = threading.Thread(
        target=execute_remote_ask_job,
        kwargs={"validated": ask_env, "home": home_host},
        daemon=True,
    )
    t.start()
    assert started.wait(timeout=3.0)

    # Send a mid-flight steer from phone
    steer_payload = build_a2a_task_steer(
        context_id="thr-c3-live",
        task_id="ask-c3-1",
        message="Keep it under 3 bullets",
        mode="steer",
    )
    steer_payload["steer_id"] = "st-c3-1"
    steer_env = build_envelope(
        msg_type="task/steer",
        payload=steer_payload,
        device_cert=cert_phone,
        ttl_s=300,
    )
    gw_steer = wrap_envelope(dev_phone.keys, dev_host.pubkey_hex, steer_env)
    rep_steer = process_gift_wrap_batch([gw_steer], home=home_host, handle_remote_asks=True)
    assert rep_steer.asks_steered == 1

    release.set()
    t.join(timeout=3.0)
    assert not t.is_alive()

    # Collect SSE events emitted on host ThreadManager.event_bus
    bus_events: list[dict[str, Any]] = []
    while not ev_q.empty():
        item = ev_q.get_nowait()
        if item is not None:
            bus_events.append(item)
    tm.event_bus.unsubscribe(ev_q)

    thread_updates = [e["data"] for e in bus_events if e["type"] == "thread_updated"]
    # 1. Start of remote ask published thread_updated with user_message + assistant_message!
    start_updates = [
        d
        for d in thread_updates
        if isinstance(d.get("user_message"), dict) and isinstance(d.get("assistant_message"), dict)
    ]
    assert len(start_updates) == 1
    assert start_updates[0]["user_message"]["text"] == "Summarize status from phone"
    assert start_updates[0]["assistant_message"]["status"] == "working"
    assert start_updates[0]["thread"]["id"] == "thr-c3-live"

    # 2. Phone steer persisted meta={"steered": True, "mode": "steer", "steer_id": "st-c3-1"}
    #    (NOT "steer": True) and published thread_updated with message!
    steer_updates = [
        d
        for d in thread_updates
        if isinstance(d.get("message"), dict)
        and d["message"].get("text") == "Keep it under 3 bullets"
    ]
    assert len(steer_updates) == 1
    assert steer_updates[0]["steered"] is True
    assert steer_updates[0]["message"]["meta"]["steered"] is True
    assert "steer" not in steer_updates[0]["message"]["meta"]
    assert steer_updates[0]["message"]["meta"]["mode"] == "steer"

    persisted_msgs = tm.get_messages("thr-c3-live")
    steer_rows = [m for m in persisted_msgs if m["text"] == "Keep it under 3 bullets"]
    assert len(steer_rows) == 1
    assert steer_rows[0]["meta"]["steered"] is True
    assert "steer" not in steer_rows[0]["meta"]

    # 3. C2: Seed workers on public thread AND local_only thread, verify thread/sync_res!
    tm.upsert_worker(
        {
            "worker_id": "wrk-pub-1",
            "thread_id": "thr-c3-live",
            "kind": "local",
            "label": "Scan logs",
            "status": "completed",
            "status_message": "Done",
            "summary": "Found 0 errors",
        }
    )
    tm.create_thread(thread_id="thr-vault-c2", title="Vault", space_id="vault")
    tm.upsert_worker(
        {
            "worker_id": "wrk-vault-1",
            "thread_id": "thr-vault-c2",
            "kind": "local",
            "label": "SECRET_VAULT_WORKER",
            "status": "running",
            "summary": "TOP_SECRET_WORKER_SUMMARY",
        }
    )

    pub_sync_env = build_envelope(
        msg_type="thread/sync_req",
        payload=build_thread_sync_req(thread_id="thr-c3-live", sync_id="sync-c2-pub"),
        device_cert=cert_phone,
        ttl_s=300,
    )
    vault_sync_env = build_envelope(
        msg_type="thread/sync_req",
        payload=build_thread_sync_req(thread_id="thr-vault-c2", sync_id="sync-c2-vault"),
        device_cert=cert_phone,
        ttl_s=300,
    )
    process_gift_wrap_batch(
        [
            wrap_envelope(dev_phone.keys, dev_host.pubkey_hex, pub_sync_env),
            wrap_envelope(dev_phone.keys, dev_host.pubkey_hex, vault_sync_env),
        ],
        home=home_host,
        handle_remote_asks=True,
    )

    pub_res = None
    vault_res = None
    for row in NetOutboxDB(home=home_host).pending_outbox():
        _s, raw = unwrap_gift_wrap(dev_phone.keys, Event.from_json(row["event_json"]))
        if raw["type"] == "thread/sync_res":
            if raw["payload"].get("sync_id") == "sync-c2-pub":
                pub_res = raw["payload"]
            elif raw["payload"].get("sync_id") == "sync-c2-vault":
                vault_res = raw["payload"]

    assert pub_res is not None
    assert pub_res["ok"] is True
    assert len(pub_res["workers"]) == 1
    assert pub_res["workers"][0]["worker_id"] == "wrk-pub-1"
    assert pub_res["workers"][0]["label"] == "Scan logs"
    assert pub_res["workers"][0]["status"] == "completed"
    assert pub_res["workers"][0]["summary"] == "Found 0 errors"

    assert vault_res is not None
    assert vault_res["ok"] is False
    assert vault_res["workers"] == []
    assert "SECRET_VAULT_WORKER" not in json.dumps(vault_res)
    assert "TOP_SECRET_WORKER_SUMMARY" not in json.dumps(vault_res)


# ── C4: Revoked Device Chrome Teardown + Fresh #pair= / ?p= Precedence ───────


def test_c4_revoked_set_app_mode_home_and_fresh_pair_precedence(tmp_path: Path) -> None:
    """Revoked devices drop paired chrome via setAppMode('home'); fresh invites bypass dead pairing."""
    app_js = (VIEWER_DIR / "app.js").read_text(encoding="utf-8")

    revoked_fn = re.search(
        r"function handleSelfRevokedIfNeeded\(device, mySession\)\s*\{.*?\n\}", app_js, re.S
    )
    assert revoked_fn is not None
    assert 'setAppMode("home");' in revoked_fn.group(0)
    assert "closeAllOverlays();" in revoked_fn.group(0)

    boot_fn = re.search(r"async function boot\(\)\s*\{.*?\n\}", app_js, re.S)
    assert boot_fn is not None
    boot_src = boot_fn.group(0)
    assert "await loadRevokedPubkeys()" in boot_src
    assert "isFreshPairingCode(parsed.pair, existing)" in boot_src
    assert "await idbClearAll();" in boot_src
    assert boot_src.index("await loadRevokedPubkeys()") < boot_src.index(
        "await activatePairedViewer("
    )

    # Run real isFreshPairingCode against real sp2_ invites in Node
    ensure_owner_host_initialized(home=tmp_path)
    save_network_config(NetworkConfig(relay_url="https://relay.mysyke.com"), home=tmp_path)
    inv_fresh = create_pairing_invite(home=tmp_path, allow_coadmin=False)
    code_fresh = inv_fresh.encode()

    fresh_fn = re.search(r"function isFreshPairingCode\(.*?\)\s*\{.*?\n\}", app_js, re.S)
    assert fresh_fn is not None
    peer_js_path = str(VIEWER_DIR / "peer_client.js")
    out = _run_node_module(
        f"""
        import {{ decodePairingCode, extractInviteCodeFromInput }} from {json.dumps(peer_js_path)};
        {fresh_fn.group(0)}

        const freshCode = {json.dumps(code_fresh)};
        const inv = decodePairingCode(freshCode);
        const now = Math.floor(Date.now() / 1000);

        console.log(JSON.stringify({{
          freshNoExisting: isFreshPairingCode(freshCode, null, now),
          freshDifferentNonce: isFreshPairingCode(freshCode, {{ inviteNonce: "0000000000000000" }}, now),
          alreadyUsedSameNonce: isFreshPairingCode(freshCode, {{ inviteNonce: inv.nonce }}, now),
          expiredInvite: isFreshPairingCode(freshCode, null, inv.expiresAt + 10),
          bogusCode: isFreshPairingCode("not-a-code", null, now),
        }}));
        """
    )
    assert out == {
        "freshNoExisting": True,
        "freshDifferentNonce": True,
        "alreadyUsedSameNonce": False,
        "expiredInvite": False,
        "bogusCode": False,
    }


# ── C5: Descriptive Desktop Browser Naming ────────────────────────────────────


def test_c5_descriptive_browser_device_names() -> None:
    """Desktop browsers get descriptive names (e.g. Chrome · Mac) while mobile stays clean."""
    peer_js_path = str(VIEWER_DIR / "peer_client.js")
    out = _run_node_module(
        f"""
        import {{ detectBrowserDeviceName }} from {json.dumps(peer_js_path)};

        console.log(JSON.stringify({{
          arcMac: detectBrowserDeviceName({{
            userAgent: "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36 Arc/1.72.0",
            platform: "MacIntel",
            maxTouchPoints: 0,
          }}),
          chromeMac: detectBrowserDeviceName({{
            userAgent: "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
            platform: "MacIntel",
            maxTouchPoints: 0,
          }}),
          safariMac: detectBrowserDeviceName({{
            userAgent: "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Version/18.1 Safari/605.1.15",
            platform: "MacIntel",
            maxTouchPoints: 0,
          }}),
          firefoxLinux: detectBrowserDeviceName({{
            userAgent: "Mozilla/5.0 (X11; Linux x86_64; rv:132.0) Gecko/20100101 Firefox/132.0",
            platform: "Linux x86_64",
            maxTouchPoints: 0,
          }}),
          edgeWindows: detectBrowserDeviceName({{
            userAgent: "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0",
            platform: "Win32",
            maxTouchPoints: 0,
          }}),
          unknownMac: detectBrowserDeviceName({{
            userAgent: "CustomViewer/1.0 (Macintosh)",
            platform: "MacIntel",
            maxTouchPoints: 0,
          }}),
          iphone: detectBrowserDeviceName({{
            userAgent: "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148 Safari/604.1",
            platform: "iPhone",
            maxTouchPoints: 5,
          }}),
          ipadDesktopMode: detectBrowserDeviceName({{
            userAgent: "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Version/18.0 Safari/605.1.15",
            platform: "MacIntel",
            maxTouchPoints: 5,
          }}),
          androidPhone: detectBrowserDeviceName({{
            userAgent: "Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 Chrome/131.0.0.0 Mobile Safari/537.36",
            platform: "Linux armv8l",
            maxTouchPoints: 5,
          }}),
          androidTablet: detectBrowserDeviceName({{
            userAgent: "Mozilla/5.0 (Linux; Android 15; Tablet) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
            platform: "Linux armv8l",
            maxTouchPoints: 5,
          }}),
        }}));
        """
    )

    assert out == {
        "arcMac": "Arc · Mac",
        "chromeMac": "Chrome · Mac",
        "safariMac": "Safari · Mac",
        "firefoxLinux": "Firefox · Linux",
        "edgeWindows": "Edge · Windows",
        "unknownMac": "Browser · Mac",
        "iphone": "iPhone",
        "ipadDesktopMode": "iPad",
        "androidPhone": "Android",
        "androidTablet": "Android Tablet",
    }


# ── C8: SAS Cancel Button & Clearer Confirmation Copy ─────────────────────────


def test_c8_sas_cancel_button_abort_signal_and_copy(tmp_path: Path) -> None:
    """#sasCancelBtn exists in #sasBox, aborts pairing cleanly, and SAS copy names Pair device."""
    html = (VIEWER_DIR / "index.html").read_text(encoding="utf-8")
    app_js = (VIEWER_DIR / "app.js").read_text(encoding="utf-8")

    sas_box = re.search(r'<div class="sas-box" id="sasBox"[^>]*>.*?</div>\s*\n\s*<!--', html, re.S)
    assert sas_box is not None
    assert 'id="sasCancelBtn"' in sas_box.group(0)
    assert "Cancel" in sas_box.group(0)

    assert "Approve in the Pair device window (or terminal) on ${hostName}" in app_js
    assert "function cancelActivePairing(" in app_js
    assert 'sasCancelBtn.addEventListener("click"' in app_js
    assert "{ signal: controller.signal }" in app_js

    # Verify startBrowserPairing rejects immediately with AbortError when signal is aborted
    ensure_owner_host_initialized(home=tmp_path)
    save_network_config(NetworkConfig(relay_url="https://relay.mysyke.com"), home=tmp_path)
    code = create_pairing_invite(home=tmp_path, allow_coadmin=False).encode()
    peer_js_path = str(VIEWER_DIR / "peer_client.js")
    out = _run_node_module(
        f"""
        import {{ startBrowserPairing }} from {json.dumps(peer_js_path)};
        const ac = new AbortController();
        ac.abort();
        let errName = "";
        try {{
          await startBrowserPairing({json.dumps(code)}, null, {{ signal: ac.signal }});
        }} catch (e) {{
          errName = e && e.name || "";
        }}
        console.log(JSON.stringify({{ errName }}));
        """
    )
    assert out["errName"] == "AbortError"


# ── Phone PWA Polish & Safe Markdown XSS Verification ─────────────────────────


def test_phone_pwa_polish_and_safe_markdown_no_xss() -> None:
    """Verify keyboard gap fix, drawer theme toggles, thread switcher, no backticks, safe markdown."""
    html = (VIEWER_DIR / "index.html").read_text(encoding="utf-8")
    app_js = (VIEWER_DIR / "app.js").read_text(encoding="utf-8")
    peer_js = (VIEWER_DIR / "peer_client.js").read_text(encoding="utf-8")

    # 1. Virtual keyboard dead bottom gap removed
    kb_composer = re.search(r"body\.keyboard-open\s+\.ask-composer\s*\{([^}]*)\}", html, re.S)
    assert kb_composer is not None
    assert "env(safe-area-inset-bottom" not in kb_composer.group(1)
    assert "padding-bottom: 8px;" in kb_composer.group(1)

    # 2. Drawer header theme toggles present and wired
    assert 'id="pagesThemeToggleBtn"' in html
    assert 'id="askThemeToggleBtn"' in html
    assert "pagesThemeToggleBtn" in app_js and "askThemeToggleBtn" in app_js

    # 3. Distinct thread switcher, Loading thread… state, and preserved remoteThreads on Clear
    assert ".thread-switcher" in html and ".thread-chip" in html
    assert 'lbl.textContent = "Threads";' in app_js
    assert 'strong.textContent = "Loading thread…";' in app_js
    clear_block = re.search(r'clearAskBtn\.addEventListener\("click".*?\n\}\);', app_js, re.S)
    assert clear_block is not None
    assert "preservedRemoteThreads" in clear_block.group(0)

    # 4. Zero raw backticks in unpaired/error cards and peer_client.js pairing errors
    assert "Open Pair device in Syke on your computer" in app_js
    assert "`syke peers pair --browser`" not in app_js
    assert "`syke peers pair --browser`" not in peer_js
    assert "`sp2_…`" not in app_js

    # 5. Compact mobile reader #removePageBtn at <= 600px
    assert "@media (max-width: 600px)" in html
    assert 'body[data-mode="paired"] #removePageBtn' in html

    # 6. Real Node DOM execution of appendInlineFormatted + renderSafeMarkdown (zero innerHTML / zero XSS)
    parse_href_fn = re.search(r"function parseSafeHttpHref\(rawUrl\)\s*\{.*?\n\}", app_js, re.S)
    inline_fn = re.search(
        r"function appendInlineFormatted\(parent, text, \{ allowLinks = true \} = \{\}\)\s*\{.*?\n\}",
        app_js,
        re.S,
    )
    md_fn = re.search(
        r"function renderSafeMarkdown\(container, rawText\)\s*\{.*?\n\}", app_js, re.S
    )
    assert parse_href_fn is not None and inline_fn is not None and md_fn is not None

    md_sample = "\n".join(
        [
            "Hello *italic* and **`bold_code`** and 2 * 3 * 4.",
            "Visit [Syke Docs](https://example.com/docs) and [evil](javascript:alert(1)) and [data](data:text/html,boom).",
            "Raw XSS: <img src=x onerror=alert(1)>",
            "> Quoted **thought** with *emphasis*",
            "---",
        ]
    )

    out = _run_node_module(
        f"""
        function makeEl(tag) {{
          const node = {{
            tag,
            attrs: {{}},
            children: [],
            _text: "",
            appendChild(child) {{
              this.children.push(child);
              return child;
            }},
            get textContent() {{
              return this._text;
            }},
            set textContent(v) {{
              this._text = String(v);
              this.children = [];
            }},
          }};
          for (const prop of ["href", "target", "rel"]) {{
            Object.defineProperty(node, prop, {{
              get() {{ return node.attrs[prop] || ""; }},
              set(v) {{ node.attrs[prop] = String(v); }},
            }});
          }}
          return node;
        }}

        globalThis.document = {{
          createElement(tag) {{ return makeEl(tag); }},
          createTextNode(t) {{ return {{ text: String(t) }}; }},
        }};

        {parse_href_fn.group(0)}
        {inline_fn.group(0)}
        {md_fn.group(0)}

        const root = makeEl("div");
        renderSafeMarkdown(root, {json.dumps(md_sample)});

        function serialize(n) {{
          if ("text" in n) return n.text;
          const out = {{ tag: n.tag }};
          if (Object.keys(n.attrs).length) out.attrs = n.attrs;
          if (n.children.length) out.children = n.children.map(serialize);
          else if (n._text) out.text = n._text;
          return out;
        }}
        console.log(JSON.stringify(serialize(root)));
        """
    )

    serialized_str = json.dumps(out)
    # No literal backticks leaked around bold_code
    assert "`bold_code`" not in serialized_str
    # No javascript: or data: hrefs created
    assert "javascript:" not in json.dumps([c for c in out["children"] if c.get("tag") == "a"])
    assert '"href": "javascript:' not in serialized_str
    assert '"href": "data:' not in serialized_str
    # No <img> element created from XSS payload
    assert '"tag": "img"' not in serialized_str

    p0, p1, p2, bq, hr = out["children"]
    assert p0["tag"] == "p"
    assert {"tag": "em", "children": ["italic"]} in p0["children"]
    assert {"tag": "strong", "children": [{"tag": "code", "text": "bold_code"}]} in p0["children"]
    assert " and 2 * 3 * 4." in p0["children"]

    assert p1["tag"] == "p"
    links = [c for c in p1["children"] if isinstance(c, dict) and c.get("tag") == "a"]
    assert links == [
        {
            "tag": "a",
            "attrs": {
                "href": "https://example.com/docs",
                "target": "_blank",
                "rel": "noopener noreferrer",
            },
            "children": ["Syke Docs"],
        }
    ]
    assert any(isinstance(c, str) and "[evil](javascript:alert(1))" in c for c in p1["children"])

    assert p2["tag"] == "p"
    assert p2["children"] == ["Raw XSS: <img src=x onerror=alert(1)>"]

    assert bq["tag"] == "blockquote"
    assert bq["children"][0]["tag"] == "p"
    assert {"tag": "strong", "children": ["thought"]} in bq["children"][0]["children"]
    assert {"tag": "em", "children": ["emphasis"]} in bq["children"][0]["children"]

    assert hr == {"tag": "hr"}

    # 7. Byte-for-byte mirror parity + zero innerHTML
    for name in ("index.html", "app.js", "peer_client.js"):
        assert (VIEWER_DIR / name).read_bytes() == (ASSETS_DIR / name).read_bytes()
    for src in (app_js, peer_js):
        assert ".innerHTML" not in src
        assert ".outerHTML" not in src
        assert "insertAdjacentHTML" not in src
