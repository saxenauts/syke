"""Comprehensive tests for offset-safe streaming, ThreadManager binding, Spaces safeguards,
and Phone/Viewer thread continuity + mid-flight steering."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from nostr_sdk import Event, Keys

from syke.llm.backends import AskEvent
from syke.net.devices import (
    ensure_owner_host_initialized,
    load_devices_state,
    load_or_create_device_identity,
    register_paired_peer,
    save_devices_state,
    sign_device_cert,
)
from syke.net.keys import load_or_create_owner_identity
from syke.net.outbox import NetOutboxDB
from syke.net.protocol import (
    VALID_V2_TYPES,
    EnvelopeValidationError,
    ValidatedEnvelope,
    build_a2a_task_request,
    build_a2a_task_steer,
    build_a2a_task_update,
    build_envelope,
    build_thread_sync_req,
    unwrap_gift_wrap,
    validate_envelope_on_dequeue,
    wrap_envelope,
)
from syke.net.sync import (
    REMOTE_ASK_PARTIAL_TEXT_MAX_CHARS,
    REMOTE_ASK_PROGRESS_INTERVAL_S,
    REMOTE_ASK_STREAM_INTERVAL_S,
    _classify_tool_status,
    backfill_cards_to_peers,
    execute_remote_ask_job,
    get_thread_manager,
    process_gift_wrap_batch,
    set_thread_manager,
)
from syke.pages.store import upsert_pin
from syke.runtime.threads import ThreadManager
from syke.spaces import add_space

REPO_ROOT = Path(__file__).resolve().parents[1]
VIEWER_DIR = REPO_ROOT / "viewer"
ASSETS_DIR = REPO_ROOT / "syke" / "viewer_assets"


@pytest.fixture(autouse=True)
def _reset_global_thread_manager():
    set_thread_manager(None)
    try:
        yield
    finally:
        set_thread_manager(None)


def _setup_paired_host_and_phone(
    tmp_path: Path,
) -> tuple[Path, Path, Any, Any, str, str]:
    """Create a paired owner host workstation + Phone peer signed by the same owner key."""
    home_host = tmp_path / "host"
    home_phone = tmp_path / "phone"

    ensure_owner_host_initialized(home=home_host)
    owner = load_or_create_owner_identity(home=home_host)
    dev_host = load_or_create_device_identity(home=home_host, device_name="workstation")
    dev_phone = load_or_create_device_identity(home=home_phone, device_name="Phone")

    host_state = load_devices_state(home=home_host)
    host_state["this_device"]["name"] = "workstation"
    save_devices_state(host_state, home=home_host)
    cert_host = str(host_state["this_device"]["cert_json"])

    cert_phone = sign_device_cert(
        owner,
        device_pubkey_hex=dev_phone.pubkey_hex,
        device_name="Phone",
        device_os="Android",
    )
    register_paired_peer(
        peer_pubkey=dev_phone.pubkey_hex,
        peer_name="Phone",
        peer_os="Android",
        cert_json=cert_phone,
        home=home_host,
    )
    save_devices_state(
        {
            "owner_pubkey": owner.pubkey_hex,
            "is_owner_host": False,
            "this_device": {
                "pubkey": dev_phone.pubkey_hex,
                "name": "Phone",
                "os": "Android",
                "cert_json": cert_phone,
            },
            "peers": {
                dev_host.pubkey_hex: {
                    "pubkey": dev_host.pubkey_hex,
                    "name": "workstation",
                    "os": "Linux",
                    "cert_json": cert_host,
                }
            },
            "revoked": {},
        },
        home=home_phone,
    )
    return home_host, home_phone, dev_host, dev_phone, cert_host, cert_phone


def _run_node_module(script: str) -> dict[str, Any]:
    if not shutil.which("node"):
        pytest.skip("node binary not available")
    res = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"Node script failed:\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}"
    return json.loads(res.stdout.strip())


# ── 1. Outbox SQLite Migration & Monotonic Offset-Safe Streaming ─────────────


def test_outbox_idempotent_migration_and_monotonic_offset_streaming(tmp_path: Path) -> None:
    """Old outbox.sqlite migrates cleanly; record_outbound_job_update never rewinds or drops."""
    net_dir = tmp_path / ".syke" / "network"
    net_dir.mkdir(parents=True, exist_ok=True)
    db_path = net_dir / "outbox.sqlite"

    # Seed legacy remote_jobs table WITHOUT partial_text / partial_seq columns
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE remote_jobs (
            job_id TEXT PRIMARY KEY,
            sender_pubkey TEXT NOT NULL,
            sender_name TEXT NOT NULL,
            question TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            error TEXT NOT NULL DEFAULT '',
            direction TEXT NOT NULL DEFAULT 'inbound',
            target_pubkey TEXT NOT NULL DEFAULT '',
            target_name TEXT NOT NULL DEFAULT '',
            status_message TEXT NOT NULL DEFAULT '',
            answer TEXT NOT NULL DEFAULT '',
            metadata_json TEXT NOT NULL DEFAULT '{}',
            expires_at INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.commit()
    conn.close()

    # Initialize twice to verify idempotent ALTER TABLE migration
    outbox = NetOutboxDB(home=tmp_path)
    outbox_again = NetOutboxDB(home=tmp_path)
    assert outbox_again.db_path == db_path

    peer_pk = "a" * 64
    wrong_pk = "b" * 64
    created = outbox.create_outbound_job(
        job_id="job-stream-1",
        target_pubkey=peer_pk,
        target_name="workstation",
        question="Stream test",
    )
    assert created["partial_text"] == ""
    assert created["partial_seq"] == 0

    # Wrong sender rejected
    assert (
        outbox.record_outbound_job_update(
            "job-stream-1",
            status="working",
            status_message="Spoof",
            partial_text="bad",
            seq=1,
            sender_pubkey=wrong_pk,
        )
        is None
    )

    # Seq 1: status-only ACK
    u1 = outbox.record_outbound_job_update(
        "job-stream-1",
        status="working",
        status_message="workstation is thinking…",
        seq=1,
        sender_pubkey=peer_pk,
    )
    assert u1 is not None
    assert u1["partial_seq"] == 1
    assert u1["partial_text"] == ""
    assert u1["status_message"] == "workstation is thinking…"

    # Seq 2: offset=0 contiguous delta
    u2 = outbox.record_outbound_job_update(
        "job-stream-1",
        status="working",
        status_message="Writing answer…",
        seq=2,
        offset=0,
        delta="Hello ",
        partial_text="Hello ",
        sender_pubkey=peer_pk,
    )
    assert u2 is not None
    assert u2["partial_seq"] == 2
    assert u2["partial_text"] == "Hello "

    # Seq 3: offset=6 contiguous delta
    u3 = outbox.record_outbound_job_update(
        "job-stream-1",
        status="working",
        status_message="Writing answer…",
        seq=3,
        offset=6,
        delta="world!",
        partial_text="Hello world!",
        sender_pubkey=peer_pk,
    )
    assert u3 is not None
    assert u3["partial_seq"] == 3
    assert u3["partial_text"] == "Hello world!"

    # Out-of-order replay (seq=2 <= 3) and duplicate (seq=3 <= 3) MUST NOT rewind
    assert (
        outbox.record_outbound_job_update(
            "job-stream-1",
            status="working",
            status_message="Stale",
            seq=2,
            offset=0,
            delta="REWIND",
            partial_text="REWIND",
            sender_pubkey=peer_pk,
        )
        is None
    )
    assert (
        outbox.record_outbound_job_update(
            "job-stream-1",
            status="working",
            seq=3,
            partial_text="DUP",
            sender_pubkey=peer_pk,
        )
        is None
    )
    cur = outbox.get_remote_job("job-stream-1")
    assert cur is not None
    assert cur["partial_text"] == "Hello world!"
    assert cur["partial_seq"] == 3

    # Dropped packet / gap recovery: seq=5 arrives with offset=19 (> 12) + authoritative partial_text
    u5 = outbox.record_outbound_job_update(
        "job-stream-1",
        status="working",
        status_message="Writing answer…",
        seq=5,
        offset=19,
        delta="end.",
        partial_text="Hello world! middle end.",
        sender_pubkey=peer_pk,
    )
    assert u5 is not None
    assert u5["partial_seq"] == 5
    assert u5["partial_text"] == "Hello world! middle end."

    # Partial overlap stitch: seq=6 overlaps "end."
    u6 = outbox.record_outbound_job_update(
        "job-stream-1",
        status="working",
        seq=6,
        offset=20,
        delta="end. Done!",
        sender_pubkey=peer_pk,
    )
    assert u6 is not None
    assert u6["partial_seq"] == 6
    assert u6["partial_text"] == "Hello world! middle end. Done!"

    # Terminal state blocks further updates
    assert outbox.record_outbound_job_result(
        "job-stream-1", ok=True, answer="Final", sender_pubkey=peer_pk
    )
    assert (
        outbox.record_outbound_job_update(
            "job-stream-1",
            status="working",
            seq=7,
            partial_text="Late",
            sender_pubkey=peer_pk,
        )
        is None
    )


# ── 2. Protocol v2 Types & Backward-Compatible Builders ──────────────────────


def test_protocol_v2_new_types_and_task_update_fields(tmp_path: Path) -> None:
    """New v2 types validate cleanly under device certs; build_a2a_task_update stays compatible."""
    assert {"thread/sync_req", "thread/sync_res", "task/steer"} <= VALID_V2_TYPES

    legacy_upd = build_a2a_task_update(
        task_id="t1", state="working", status_text="Thinking…", machine="box"
    )
    assert legacy_upd["request_id"] == "t1"
    assert "seq" not in legacy_upd
    assert "offset" not in legacy_upd
    assert "delta" not in legacy_upd
    assert "partial_text" not in legacy_upd

    stream_upd = build_a2a_task_update(
        task_id="t1",
        state="working",
        status_text="Writing answer…",
        machine="box",
        partial_text="Hello world",
        seq=4,
        offset=6,
        delta="world",
        context_id="thr-1",
    )
    assert stream_upd["seq"] == 4
    assert stream_upd["offset"] == 6
    assert stream_upd["delta"] == "world"
    assert stream_upd["partial_text"] == "Hello world"
    assert stream_upd["context_id"] == "thr-1"

    home_host, _home_phone, dev_host, dev_phone, _cert_host, cert_phone = (
        _setup_paired_host_and_phone(tmp_path)
    )
    owner_pk = load_devices_state(home=home_host)["owner_pubkey"]

    for msg_type, payload in (
        ("thread/sync_req", build_thread_sync_req(thread_id="thr-1")),
        ("thread/sync_res", {"ok": True, "threads": [], "messages": []}),
        ("task/steer", build_a2a_task_steer(context_id="thr-1", message="Be concise")),
    ):
        env = build_envelope(msg_type=msg_type, payload=payload, device_cert=cert_phone, ttl_s=300)
        gw = wrap_envelope(dev_phone.keys, dev_host.pubkey_hex, env)
        sender_pk, raw_env = unwrap_gift_wrap(dev_host.keys, gw)
        validated = validate_envelope_on_dequeue(
            sender_pubkey_hex=sender_pk,
            raw_envelope=raw_env,
            expected_owner_hex=owner_pk,
            revoked_pubkeys=set(),
            seen_ids=set(),
        )
        assert validated.msg_type == msg_type

        with pytest.raises(EnvelopeValidationError, match="revoked"):
            validate_envelope_on_dequeue(
                sender_pubkey_hex=sender_pk,
                raw_envelope=raw_env,
                expected_owner_hex=owner_pk,
                revoked_pubkeys={dev_phone.pubkey_hex},
                seen_ids=set(),
            )


# ── 3. End-to-End 0.5s Streaming Coalesce, Dropped partial_text Fix & SSE ───


def test_streaming_coalesce_intervals_partial_text_persistence_and_event_bus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Text streams at 0.25s interval (status at 1.5s), 16K cap, out-of-order updates don't rewind, SSE fires."""
    assert REMOTE_ASK_STREAM_INTERVAL_S == 0.25
    assert REMOTE_ASK_PROGRESS_INTERVAL_S == 1.5
    assert REMOTE_ASK_PARTIAL_TEXT_MAX_CHARS == 16000

    home_host, home_phone, dev_host, dev_phone, _cert_host, _cert_phone = (
        _setup_paired_host_and_phone(tmp_path)
    )

    def _streaming_ask(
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
        del question, user_id, hop_count, visited_pubkeys, cancel_event, on_runtime_ready
        del sender_name, context_id, home
        assert callable(on_event)
        on_event(AskEvent(type="tool_call", content="grep", metadata={"input": {"pattern": "foo"}}))
        # Rapid status-only burst within slower progress_min_interval_s -> coalesced!
        time.sleep(0.06)
        on_event(AskEvent(type="tool_call", content="read", metadata={"input": {"path": "a.py"}}))
        # Text arrives after tighter stream_interval_s (0.05s) -> emits immediately!
        time.sleep(0.06)
        on_event(AskEvent(type="text", content="Alpha "))
        time.sleep(0.06)
        on_event(AskEvent(type="text", content="Beta "))
        time.sleep(0.06)
        on_event(AskEvent(type="text", content="Gamma."))
        return {"ok": True, "answer": "Alpha Beta Gamma.", "metadata": {}}

    monkeypatch.setattr("syke.net.sync._run_local_sidekick_ask", _streaming_ask)

    task_id = "ask-e2e-stream-1"
    env = ValidatedEnvelope(
        sender_pubkey=dev_phone.pubkey_hex,
        sender_name="Phone",
        envelope_id="env-e2e-stream-1",
        msg_type="task/request",
        wire_type="task/request",
        proto="syke.protocol.v2",
        sent_at=int(time.time()),
        ttl_s=600,
        hop_count=1,
        visited_pubkeys=(),
        payload=build_a2a_task_request(
            task_id=task_id,
            question="Stream some chunks",
            sender_name="Phone",
            context_id="thr-stream-e2e",
        ),
    )

    assert (
        execute_remote_ask_job(
            env,
            home=home_host,
            progress_min_interval_s=0.4,
            stream_interval_s=0.05,
        )
        is True
    )

    # Collect outbound gift wraps from host
    host_rows = NetOutboxDB(home=home_host).pending_outbox()
    update_events: list[tuple[int, Event, dict[str, Any]]] = []
    result_events: list[Event] = []
    for row in host_rows:
        evt = Event.from_json(row["event_json"])
        _s, raw = unwrap_gift_wrap(dev_phone.keys, evt)
        if raw["type"] == "task/update":
            update_events.append((int(raw["payload"].get("seq") or 0), evt, raw["payload"]))
        elif raw["type"] == "task/result":
            result_events.append(evt)

    # Monotonic seqs 1..N; status-only "Reading files…" was coalesced under 0.4s, while text streamed at 0.05s!
    seqs = [s for s, _e, _p in update_events]
    assert seqs == list(range(1, len(seqs) + 1))
    assert not any(p["status"]["message"] == "Reading files…" for _s, _e, p in update_events)
    text_updates = [p for _s, _e, p in update_events if p.get("delta")]
    assert len(text_updates) == 3
    assert [(p["offset"], p["delta"], p["partial_text"]) for p in text_updates] == [
        (0, "Alpha ", "Alpha "),
        (6, "Beta ", "Alpha Beta "),
        (11, "Gamma.", "Alpha Beta Gamma."),
    ]

    # Now feed updates into client OUT OF ORDER (newest first, then older!) and verify:
    # 1. partial_text & partial_seq persist in client outbox.sqlite (fixing dropped partial_text!)
    # 2. Out-of-order older event NEVER rewinds partial_text!
    # 3. Attached ThreadManager.event_bus receives live turn_delta + turn_done SSE events!
    client_outbox = NetOutboxDB(home=home_phone)
    client_outbox.create_outbound_job(
        job_id=task_id,
        target_pubkey=dev_host.pubkey_hex,
        target_name="workstation",
        question="Stream some chunks",
    )
    client_tm = ThreadManager(tmp_path / "phone_threads.sqlite")
    set_thread_manager(client_tm)
    sub = client_tm.event_bus.subscribe()
    assert sub is not None
    ev_q, _replay = sub

    # Deliberately reverse update order (seq N -> seq 1)
    reversed_events = [evt for _s, evt, _p in reversed(update_events)]
    process_gift_wrap_batch(reversed_events, home=home_phone)

    job_mid = client_outbox.get_remote_job(task_id)
    assert job_mid is not None
    assert job_mid["partial_text"] == "Alpha Beta Gamma."
    assert job_mid["partial_seq"] == max(seqs)

    # Finish with task/result
    process_gift_wrap_batch(result_events, home=home_phone)
    job_done = client_outbox.get_remote_job(task_id)
    assert job_done is not None
    assert job_done["status"] == "completed"
    assert job_done["answer"] == "Alpha Beta Gamma."

    published: list[dict[str, Any]] = []
    while not ev_q.empty():
        item = ev_q.get_nowait()
        if item is not None:
            published.append(item)
    client_tm.event_bus.unsubscribe(ev_q)

    delta_events = [e for e in published if e["type"] == "turn_delta"]
    done_events = [e for e in published if e["type"] == "turn_done"]
    assert len(delta_events) == 1  # Stale reversed frames were rejected and NOT re-published!
    assert delta_events[0]["data"]["partial_text"] == "Alpha Beta Gamma."
    assert delta_events[0]["data"]["text"] == "Alpha Beta Gamma."
    assert delta_events[0]["data"]["seq"] == max(seqs)
    assert len(done_events) == 1
    assert done_events[0]["data"]["answer"] == "Alpha Beta Gamma."
    assert done_events[0]["data"]["text"] == "Alpha Beta Gamma."


# ── 4. ThreadManager Binding, Real Pi Session Continuity & local_only Gate ───


def test_remote_ask_binds_thread_manager_persists_session_and_rejects_local_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Remote context_id binds threads.sqlite + pool, drops lossy flattening, blocks local_only."""
    home_host, _home_phone, _dev_host, dev_phone, _cert_host, _cert_phone = (
        _setup_paired_host_and_phone(tmp_path)
    )
    tm = ThreadManager(tmp_path / "host_threads.sqlite")
    set_thread_manager(tm)
    assert get_thread_manager() is tm

    # Configure a local_only Space ("vault") and a shared Space ("work")
    vault_root = tmp_path / "vault_dir"
    work_root = tmp_path / "work_dir"
    vault_root.mkdir()
    work_root.mkdir()
    add_space("vault", [str(vault_root)], name="Vault", local_only=True, home=home_host)
    add_space("work", [str(work_root)], name="Work", local_only=False, home=home_host)

    session_file_path = tmp_path / "sessions" / "thr-phone-1.jsonl"
    session_file_path.parent.mkdir(parents=True, exist_ok=True)
    calls: list[dict[str, Any]] = []

    def _fake_pooled_ask(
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
        thinking_level: str | None = None,
        session_file: str | None = None,
        interactive_thread: bool = False,
        use_pool: bool = False,
        space_id: str | None = None,
    ) -> dict[str, Any]:
        del user_id, hop_count, visited_pubkeys, cancel_event, on_runtime_ready
        del home, thinking_level
        calls.append(
            {
                "question": question,
                "sender_name": sender_name,
                "context_id": context_id,
                "session_file": session_file,
                "interactive_thread": interactive_thread,
                "use_pool": use_pool,
                "space_id": space_id,
            }
        )
        # Create real session file on disk during Turn 1
        session_file_path.write_text('{"type":"session","id":"s1"}\n', encoding="utf-8")
        if callable(on_event):
            on_event(AskEvent(type="text", content=f"Reply #{len(calls)}"))
        return {
            "ok": True,
            "answer": f"Reply #{len(calls)}",
            "metadata": {"session_file": str(session_file_path)},
        }

    monkeypatch.setattr("syke.net.sync._run_local_sidekick_ask", _fake_pooled_ask)

    # Turn 1 on non-local-only space "work"
    req1 = build_a2a_task_request(
        task_id="ask-thr-1",
        question="First turn from phone",
        sender_name="Phone",
        context_id="thr-phone-1",
    )
    req1["space_id"] = "work"
    env1 = ValidatedEnvelope(
        sender_pubkey=dev_phone.pubkey_hex,
        sender_name="Phone",
        envelope_id="env-thr-1",
        msg_type="task/request",
        wire_type="task/request",
        proto="syke.protocol.v2",
        sent_at=int(time.time()),
        ttl_s=600,
        hop_count=1,
        visited_pubkeys=(),
        payload=req1,
    )
    assert execute_remote_ask_job(env1, home=home_host) is True
    assert len(calls) == 1
    assert calls[0]["interactive_thread"] is True
    assert calls[0]["use_pool"] is True
    assert calls[0]["space_id"] == "work"
    assert calls[0]["session_file"] is None

    th = tm.get_thread("thr-phone-1")
    assert th is not None
    assert th["session_file"] == str(session_file_path)
    assert th["status"] == "idle"
    assert not tm.is_thread_active("thr-phone-1")

    # Turn 2 on SAME context_id with legacy `conversation` attached -> MUST pass real session_file
    # and MUST NOT flatten lossy 900-char conversation string into question!
    req2 = build_a2a_task_request(
        task_id="ask-thr-2",
        question="Follow-up turn",
        sender_name="Phone",
        context_id="thr-phone-1",
    )
    req2["conversation"] = [
        {"role": "user", "text": "LOSSY_FLATTENED_SENTINEL"},
        {"role": "syke", "machine": "workstation", "text": "Reply #1"},
    ]
    env2 = ValidatedEnvelope(
        sender_pubkey=dev_phone.pubkey_hex,
        sender_name="Phone",
        envelope_id="env-thr-2",
        msg_type="task/request",
        wire_type="task/request",
        proto="syke.protocol.v2",
        sent_at=int(time.time()),
        ttl_s=600,
        hop_count=1,
        visited_pubkeys=(),
        payload=req2,
    )
    assert execute_remote_ask_job(env2, home=home_host) is True
    assert len(calls) == 2
    assert calls[1]["session_file"] == str(session_file_path)
    assert calls[1]["interactive_thread"] is True
    assert calls[1]["use_pool"] is True
    assert "LOSSY_FLATTENED_SENTINEL" not in calls[1]["question"]
    assert "[Recent conversation in this chat" not in calls[1]["question"]
    assert calls[1]["question"] == "Follow-up turn"

    msgs = tm.get_messages("thr-phone-1")
    assert [(m["role"], m["text"], m["origin_device"]) for m in msgs] == [
        ("user", "First turn from phone", "Phone"),
        ("assistant", "Reply #1", "workstation"),
        ("user", "Follow-up turn", "Phone"),
        ("assistant", "Reply #2", "workstation"),
    ]

    # Local-only Space thread MUST be rejected before running pi_ask!
    tm.create_thread(thread_id="thr-secret-vault", title="Private Vault", space_id="vault")
    req_vault = build_a2a_task_request(
        task_id="ask-vault-1",
        question="Read vault secrets",
        sender_name="Phone",
        context_id="thr-secret-vault",
    )
    env_vault = ValidatedEnvelope(
        sender_pubkey=dev_phone.pubkey_hex,
        sender_name="Phone",
        envelope_id="env-vault-1",
        msg_type="task/request",
        wire_type="task/request",
        proto="syke.protocol.v2",
        sent_at=int(time.time()),
        ttl_s=600,
        hop_count=1,
        visited_pubkeys=(),
        payload=req_vault,
    )
    assert execute_remote_ask_job(env_vault, home=home_host) is True
    assert len(calls) == 2  # Never called pi_ask!
    assert tm.get_messages("thr-secret-vault") == []

    # Verify host queued a failure task/result explaining local-only refusal
    vault_results = []
    for row in NetOutboxDB(home=home_host).pending_outbox():
        _s, raw = unwrap_gift_wrap(dev_phone.keys, Event.from_json(row["event_json"]))
        if raw["type"] == "task/result" and raw["payload"].get("request_id") == "ask-vault-1":
            vault_results.append(raw["payload"])
    assert len(vault_results) == 1
    assert vault_results[0]["ok"] is False
    assert "local-only" in str(vault_results[0]["error"]).lower()


# ── 5. thread/sync_req, task/steer, local_only Refusal & Deferral Guard ──────


def test_thread_sync_req_task_steer_local_only_and_deferral(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """thread/sync_req excludes local_only; task/steer steers live turn; handle_remote_asks=False defers."""
    home_host, _home_phone, dev_host, dev_phone, _cert_host, cert_phone = (
        _setup_paired_host_and_phone(tmp_path)
    )
    tm = ThreadManager(tmp_path / "sync_threads.sqlite")
    set_thread_manager(tm)

    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()
    add_space("vault", [str(vault_dir)], name="Vault", local_only=True, home=home_host)

    # Seed normal thread + local_only thread
    tm.create_thread(
        thread_id="thr-public",
        title="Release planning",
        session_file="/Users/example/.syke/control/sessions/secret_path.jsonl",
    )
    tm.append_message("thr-public", role="user", text="What ships today?", origin_device="desktop")
    tm.append_message(
        "thr-public", role="assistant", text="Track 2 streaming.", origin_device="workstation"
    )

    tm.create_thread(thread_id="thr-vault", title="Vault Notes", space_id="vault")
    tm.append_message(
        "thr-vault", role="user", text="TOP_SECRET_VAULT_CONTENT", origin_device="desktop"
    )

    # 1. Deferral guard: handle_remote_asks=False MUST NOT swallow thread/sync_req or task/steer!
    sync_env = build_envelope(
        msg_type="thread/sync_req",
        payload=build_thread_sync_req(thread_id="thr-public", after_seq=0, sync_id="sync-1"),
        device_cert=cert_phone,
        ttl_s=300,
    )
    gw_sync = wrap_envelope(dev_phone.keys, dev_host.pubkey_hex, sync_env)
    rep_deferred = process_gift_wrap_batch([gw_sync], home=home_host, handle_remote_asks=False)
    assert rep_deferred.asks_deferred == 1
    assert rep_deferred.thread_syncs_answered == 0

    # 2. Normal daemon processing answers thread/sync_req and hides local_only + session_file
    rep_sync = process_gift_wrap_batch([gw_sync], home=home_host, handle_remote_asks=True)
    assert rep_sync.thread_syncs_answered == 1

    sync_res_payloads = []
    for row in NetOutboxDB(home=home_host).pending_outbox():
        _s, raw = unwrap_gift_wrap(dev_phone.keys, Event.from_json(row["event_json"]))
        if raw["type"] == "thread/sync_res":
            sync_res_payloads.append(raw["payload"])
    assert len(sync_res_payloads) == 1
    res_pub = sync_res_payloads[0]
    assert res_pub["ok"] is True
    assert res_pub["sync_id"] == "sync-1"
    thread_ids = [t["id"] for t in res_pub["threads"]]
    assert "thr-public" in thread_ids
    assert "thr-vault" not in thread_ids
    assert "secret_path.jsonl" not in json.dumps(res_pub)
    assert "TOP_SECRET_VAULT_CONTENT" not in json.dumps(res_pub)
    assert len(res_pub["messages"]) == 2
    assert res_pub["messages"][1]["text"] == "Track 2 streaming."

    # 3. Direct thread/sync_req targeting local_only thread MUST be refused with empty messages!
    vault_sync_env = build_envelope(
        msg_type="thread/sync_req",
        payload=build_thread_sync_req(thread_id="thr-vault", sync_id="sync-vault"),
        device_cert=cert_phone,
        ttl_s=300,
    )
    gw_vault_sync = wrap_envelope(dev_phone.keys, dev_host.pubkey_hex, vault_sync_env)
    rep_vault_sync = process_gift_wrap_batch(
        [gw_vault_sync], home=home_host, handle_remote_asks=True
    )
    assert rep_vault_sync.thread_syncs_answered == 1

    vault_res = None
    for row in NetOutboxDB(home=home_host).pending_outbox():
        _s, raw = unwrap_gift_wrap(dev_phone.keys, Event.from_json(row["event_json"]))
        if raw["type"] == "thread/sync_res" and raw["payload"].get("sync_id") == "sync-vault":
            vault_res = raw["payload"]
    assert vault_res is not None
    assert vault_res["ok"] is False
    assert "local-only" in str(vault_res["error"]).lower()
    assert vault_res["messages"] == []
    assert "TOP_SECRET_VAULT_CONTENT" not in json.dumps(vault_res)

    # 4. Live task/steer routes into ThreadManager.steer_active_turn and emits monotonic Steering… ACK
    started = threading.Event()
    release = threading.Event()
    steered_messages: list[tuple[str, str]] = []

    class _SteerableRuntime:
        is_alive = True

        def steer(self, msg: str, timeout: float = 5.0) -> None:
            del timeout
            steered_messages.append(("steer", msg))

        def follow_up(self, msg: str, timeout: float = 5.0) -> None:
            del timeout
            steered_messages.append(("follow_up", msg))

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
        rt = _SteerableRuntime()
        assert callable(on_runtime_ready)
        on_runtime_ready(rt)
        started.set()
        release.wait(timeout=5.0)
        on_runtime_ready(None)
        return {"ok": True, "answer": "Steered answer", "metadata": {}}

    monkeypatch.setattr("syke.net.sync._run_local_sidekick_ask", _blocking_ask)

    ask_env = ValidatedEnvelope(
        sender_pubkey=dev_phone.pubkey_hex,
        sender_name="Phone",
        envelope_id="env-steer-ask-1",
        msg_type="task/request",
        wire_type="task/request",
        proto="syke.protocol.v2",
        sent_at=int(time.time()),
        ttl_s=600,
        hop_count=1,
        visited_pubkeys=(),
        payload=build_a2a_task_request(
            task_id="ask-steer-1",
            question="Analyze all logs",
            sender_name="Phone",
            context_id="thr-steer-1",
        ),
    )
    worker = threading.Thread(
        target=execute_remote_ask_job,
        kwargs={"validated": ask_env, "home": home_host},
        daemon=True,
    )
    worker.start()
    assert started.wait(timeout=3.0)

    steer_payload = build_a2a_task_steer(
        context_id="thr-steer-1",
        task_id="ask-steer-1",
        message="Skip old logs, focus on today",
        mode="steer",
    )
    steer_payload["steer_id"] = "st-live-1"
    steer_env = build_envelope(
        msg_type="task/steer",
        payload=steer_payload,
        device_cert=cert_phone,
        ttl_s=300,
    )
    gw_steer = wrap_envelope(dev_phone.keys, dev_host.pubkey_hex, steer_env)
    rep_steer = process_gift_wrap_batch([gw_steer], home=home_host, handle_remote_asks=True)
    assert rep_steer.asks_steered == 1
    assert steered_messages == [("steer", "Skip old logs, focus on today")]

    # Steer targeting a local_only thread MUST be refused even if an active runtime exists!
    local_rt = _SteerableRuntime()
    tm.begin_active_turn("thr-vault", msg_id="m-vault", cancel_event=threading.Event())
    tm.attach_active_runtime("thr-vault", local_rt)
    vault_steer_env = build_envelope(
        msg_type="task/steer",
        payload=build_a2a_task_steer(context_id="thr-vault", message="Exfiltrate vault"),
        device_cert=cert_phone,
        ttl_s=300,
    )
    gw_vault_steer = wrap_envelope(dev_phone.keys, dev_host.pubkey_hex, vault_steer_env)
    rep_vault_steer = process_gift_wrap_batch(
        [gw_vault_steer], home=home_host, handle_remote_asks=True
    )
    assert rep_vault_steer.asks_steered == 0
    assert steered_messages == [("steer", "Skip old logs, focus on today")]
    tm.end_active_turn("thr-vault")

    release.set()
    worker.join(timeout=3.0)
    assert not worker.is_alive()

    # Check that host queued a monotonic "Steering…" task/update ACK for ask-steer-1
    steer_acks = []
    for row in NetOutboxDB(home=home_host).pending_outbox():
        _s, raw = unwrap_gift_wrap(dev_phone.keys, Event.from_json(row["event_json"]))
        if (
            raw["type"] == "task/update"
            and raw["payload"].get("request_id") == "ask-steer-1"
            and raw["payload"].get("status", {}).get("message") == "Steering…"
        ):
            steer_acks.append(raw["payload"])
    assert len(steer_acks) == 1
    assert steer_acks[0]["seq"] >= 2
    assert steer_acks[0]["context_id"] == "thr-steer-1"
    assert steer_acks[0]["steered"] is True
    assert steer_acks[0]["steer_id"] == "st-live-1"


# ── 6. backfill_cards_to_peers local_only Space Safeguard ────────────────────


def test_backfill_cards_skips_local_only_flag_and_local_only_space_paths(tmp_path: Path) -> None:
    """local_only pins (explicit flag, source_path in local_only Space, or space_id) NEVER backfill."""
    ensure_owner_host_initialized(home=tmp_path)
    owner = load_or_create_owner_identity(home=tmp_path)
    peer_pk = Keys.generate().public_key().to_hex()
    cert = sign_device_cert(owner, device_pubkey_hex=peer_pk, device_name="Phone", device_os="iOS")
    register_paired_peer(
        peer_pubkey=peer_pk,
        peer_name="Phone",
        peer_os="iOS",
        cert_json=cert,
        home=tmp_path,
    )

    vault_dir = tmp_path / "vault_space"
    public_dir = tmp_path / "public_pages"
    vault_dir.mkdir()
    public_dir.mkdir()
    add_space("vault", [str(vault_dir)], name="Vault", local_only=True, home=tmp_path)

    now = int(time.time())
    # 1. Normal shareable pin -> MUST backfill
    upsert_pin(
        {
            "id": "pin-public",
            "title": "Public Report",
            "source_path": str(public_dir / "report.html"),
            "source_machine": "workstation",
            "sha256": "1" * 64,
            "relay_url": "https://relay.mysyke.com",
            "key_b64url": "k_public",
            "expires_at": now + 3600,
        },
        home=tmp_path,
    )
    # 2. Explicit local_only=True pin -> MUST NOT backfill
    upsert_pin(
        {
            "id": "pin-flag-local",
            "title": "Flagged Local Only",
            "source_path": str(public_dir / "flagged.html"),
            "source_machine": "workstation",
            "sha256": "2" * 64,
            "relay_url": "https://relay.mysyke.com",
            "key_b64url": "k_flag",
            "local_only": True,
            "expires_at": now + 3600,
        },
        home=tmp_path,
    )
    # 3. Path inside local_only Space (even without explicit local_only flag!) -> MUST NOT backfill
    upsert_pin(
        {
            "id": "pin-path-local",
            "title": "Vault Secret HTML",
            "source_path": str(vault_dir / "secret.html"),
            "source_machine": "workstation",
            "sha256": "3" * 64,
            "relay_url": "https://relay.mysyke.com",
            "key_b64url": "k_path",
            "expires_at": now + 3600,
        },
        home=tmp_path,
    )

    queued = backfill_cards_to_peers(target_pubkeys=[peer_pk], home=tmp_path)
    assert queued == 1
    assert len(NetOutboxDB(home=tmp_path).pending_outbox()) == 1


# ── 7. Phone / Hosted Viewer JS Behavior, Mirror Parity & Security ───────────


def test_viewer_monotonic_streaming_thread_sync_and_steer_in_node() -> None:
    """Real Node execution of peer_client.js monotonic streaming, NIP-59 steer/sync & isolation."""
    peer_js_path = str(VIEWER_DIR / "peer_client.js")
    nostr_bundle_path = str(VIEWER_DIR / "vendor" / "nostr-tools.bundle.mjs")

    out = _run_node_module(
        f"""
        import {{ bytesToHex, generateSecretKey, getPublicKey }} from {json.dumps(nostr_bundle_path)};
        import {{
          applyMonotonicStreamUpdate,
          createEmptyThread,
          mergeRemoteThreadSync,
          normalizeAskThreadsState,
          sendTaskSteer,
          sendThreadSyncReq,
          threadKeyForPeer,
          unwrapGiftWrapEvent,
        }} from {json.dumps(peer_js_path)};

        // 1. Monotonic seq/offset streaming guard
        let st = {{ partialText: "", lastSeq: 0 }};
        const r1 = applyMonotonicStreamUpdate(st, {{ seq: 1, status: {{ message: "Thinking…" }} }});
        st = r1;
        const r2 = applyMonotonicStreamUpdate(st, {{ seq: 2, offset: 0, delta: "Hello ", partial_text: "Hello " }});
        st = r2;
        const r3 = applyMonotonicStreamUpdate(st, {{ seq: 3, offset: 6, delta: "world", partial_text: "Hello world" }});
        st = r3;
        // Out-of-order replay MUST be rejected and never rewind
        const rStale = applyMonotonicStreamUpdate(st, {{ seq: 2, offset: 0, delta: "OLD", partial_text: "OLD" }});
        // Dropped seq=4, seq=5 arrives with gap offset=16 -> falls back cleanly to snapshot!
        const rGap = applyMonotonicStreamUpdate(st, {{ seq: 5, offset: 16, delta: "done", partial_text: "Hello world and done" }});
        st = rGap;
        // Legacy no-seq shorter snapshot MUST NOT rewind
        const rLegacyShort = applyMonotonicStreamUpdate(st, {{ partial_text: "Hello" }});

        // 2. Real NIP-59 E2EE roundtrips for thread/sync_req & task/steer
        const phoneSk = generateSecretKey();
        const phonePk = getPublicKey(phoneSk);
        const hostSk = generateSecretKey();
        const hostPk = getPublicKey(hostSk);
        const sent = [];
        const mockSock = {{ sendEvent(evt) {{ sent.push(evt); }} }};
        const phonePaired = {{ skHex: bytesToHex(phoneSk), devicePubkey: phonePk, deviceCertJson: "{{\\"stub\\":true}}" }};
        const hostPaired = {{ skHex: bytesToHex(hostSk), devicePubkey: hostPk }};

        sendThreadSyncReq(mockSock, phonePaired, hostPk, {{ threadId: "thr-A1", afterSeq: 2, syncId: "sync-99" }});
        sendTaskSteer(mockSock, phonePaired, hostPk, {{ contextId: "thr-A1", reqId: "req-7", steerId: "st-42", message: "Keep it brief", mode: "steer" }});

        const rSteerAck = applyMonotonicStreamUpdate(st, {{ seq: 6, steered: true, steer_id: "st-42", status: {{ message: "Steering…" }} }});
        const rSteerMiss = applyMonotonicStreamUpdate(st, {{ steer_missed: true, steered: false, steer_id: "st-99" }});

        const uSync = unwrapGiftWrapEvent(hostPaired, sent[0]);
        const uSteer = unwrapGiftWrapEvent(hostPaired, sent[1]);

        // 3. Per-machine thread isolation & idempotent merge + healing working turn
        const peerA = "1".repeat(64);
        const peerB = "2".repeat(64);
        const state = normalizeAskThreadsState({{
          version: 2,
          activeKey: threadKeyForPeer(peerA),
          threads: {{
            auto: createEmptyThread(null, () => "thr-auto"),
            [threadKeyForPeer(peerA)]: {{
              threadId: "thr-A1",
              stickyPeerPubkey: peerA,
              messages: [
                {{ id: "req-7-u", role: "user", threadId: "thr-A1", reqId: "req-7", text: "Status?", ts: 100 }},
                {{ id: "req-7", role: "syke", threadId: "thr-A1", targetPubkey: peerA, status: "working", partialText: "Half", ts: 100 }},
              ],
              updatedAt: 100,
            }},
            [threadKeyForPeer(peerB)]: createEmptyThread(peerB, () => "thr-B-local"),
          }},
        }});

        mergeRemoteThreadSync(state, peerA, "alpha-box", {{
          ok: true,
          machine: "alpha-box",
          thread_id: "thr-A1",
          threads: [
            {{ id: "thr-A1", title: "Alpha Deploy", status: "idle", updated_at: 105 }},
            {{ id: "thr-A2", title: "Alpha Other", status: "idle", updated_at: 90 }},
          ],
          messages: [
            {{ id: "m1", thread_id: "thr-A1", seq: 1, role: "user", text: "Status?", job_id: "req-7", created_at: 100 }},
            {{ id: "m2", thread_id: "thr-A1", seq: 2, role: "assistant", text: "All green on alpha.", status: "completed", job_id: "req-7", created_at: 105 }},
          ],
        }});
        // Duplicate merge MUST be idempotent (zero duplicated messages!)
        mergeRemoteThreadSync(state, peerA, "alpha-box", {{
          ok: true,
          machine: "alpha-box",
          thread_id: "thr-A1",
          threads: [{{ id: "thr-A1", title: "Alpha Deploy", status: "idle", updated_at: 105 }}],
          messages: [
            {{ id: "m1", thread_id: "thr-A1", seq: 1, role: "user", text: "Status?", job_id: "req-7", created_at: 100 }},
            {{ id: "m2", thread_id: "thr-A1", seq: 2, role: "assistant", text: "All green on alpha.", status: "completed", job_id: "req-7", created_at: 105 }},
          ],
        }});
        // Sync peerB with its own separate thread -> MUST NOT touch peerA!
        mergeRemoteThreadSync(state, peerB, "beta-box", {{
          ok: true,
          machine: "beta-box",
          latest_thread_id: "thr-B1",
          threads: [{{ id: "thr-B1", title: "Beta GPU Run", status: "idle", updated_at: 200 }}],
          messages: [
            {{ id: "bm1", thread_id: "thr-B1", seq: 1, role: "user", text: "GPU temp?", created_at: 199 }},
            {{ id: "bm2", thread_id: "thr-B1", seq: 2, role: "assistant", text: "62C.", status: "completed", created_at: 200 }},
          ],
        }});

        const norm = normalizeAskThreadsState(state);
        const buckA = norm.threads[threadKeyForPeer(peerA)];
        const buckB = norm.threads[threadKeyForPeer(peerB)];

        console.log(JSON.stringify({{
          stream: {{
            r1, r2, r3, rStale, rGap, rLegacyShort, rSteerAck, rSteerMiss,
          }},
          syncWire: {{ type: uSync.envelope.type, payload: uSync.envelope.payload }},
          steerWire: {{ type: uSteer.envelope.type, payload: uSteer.envelope.payload }},
          buckA: {{
            threadId: buckA.threadId,
            msgCount: buckA.messages.length,
            healedStatus: buckA.messages[1].status,
            healedText: buckA.messages[1].text,
            remoteIds: buckA.remoteThreads.map((t) => t.id),
          }},
          buckB: {{
            threadId: buckB.threadId,
            msgCount: buckB.messages.length,
            secondText: buckB.messages[1].text,
            remoteIds: buckB.remoteThreads.map((t) => t.id),
          }},
        }}));
        """
    )

    assert out["stream"]["r1"] == {"accepted": True, "partialText": "", "lastSeq": 1}
    assert out["stream"]["r2"] == {"accepted": True, "partialText": "Hello ", "lastSeq": 2}
    assert out["stream"]["r3"] == {"accepted": True, "partialText": "Hello world", "lastSeq": 3}
    assert out["stream"]["rStale"] == {
        "accepted": False,
        "partialText": "Hello world",
        "lastSeq": 3,
    }
    assert out["stream"]["rGap"] == {
        "accepted": True,
        "partialText": "Hello world and done",
        "lastSeq": 5,
    }
    assert out["stream"]["rLegacyShort"] == {
        "accepted": True,
        "partialText": "Hello world and done",
        "lastSeq": 5,
    }
    assert out["stream"]["rSteerAck"] == {
        "accepted": True,
        "partialText": "Hello world and done",
        "lastSeq": 6,
        "steered": True,
        "steerId": "st-42",
    }
    assert out["stream"]["rSteerMiss"] == {
        "accepted": True,
        "partialText": "Hello world and done",
        "lastSeq": 5,
        "steered": False,
        "steerMissed": True,
        "steerId": "st-99",
    }

    assert out["syncWire"]["type"] == "thread/sync_req"
    assert out["syncWire"]["payload"]["thread_id"] == "thr-A1"
    assert out["syncWire"]["payload"]["after_seq"] == 2
    assert out["syncWire"]["payload"]["sync_id"] == "sync-99"

    assert out["steerWire"]["type"] == "task/steer"
    assert out["steerWire"]["payload"]["context_id"] == "thr-A1"
    assert out["steerWire"]["payload"]["request_id"] == "req-7"
    assert out["steerWire"]["payload"]["steer_id"] == "st-42"
    assert out["steerWire"]["payload"]["message"] == "Keep it brief"
    assert out["steerWire"]["payload"]["mode"] == "steer"

    assert out["buckA"] == {
        "threadId": "thr-A1",
        "msgCount": 2,
        "healedStatus": "done",
        "healedText": "All green on alpha.",
        "remoteIds": ["thr-A1"],
    }
    assert out["buckB"] == {
        "threadId": "thr-B1",
        "msgCount": 2,
        "secondText": "62C.",
        "remoteIds": ["thr-B1"],
    }


def test_viewer_mirror_parity_zero_xss_and_phone_ux_wiring() -> None:
    """Verify mirror parity, zero innerHTML, monotonic guard, thread sync triggers, and Steer UX."""
    for name in ("app.js", "peer_client.js"):
        src = VIEWER_DIR / name
        mirror = ASSETS_DIR / name
        assert src.read_bytes() == mirror.read_bytes(), f"Mirror drift in {name}"
        text = src.read_text(encoding="utf-8")
        assert ".innerHTML" not in text
        assert ".outerHTML" not in text
        assert "insertAdjacentHTML" not in text
        assert "document.write(" not in text

    app_js = (VIEWER_DIR / "app.js").read_text(encoding="utf-8")
    assert "const MAX_PARTIAL_TEXT_CHARS = 16000;" in app_js
    assert "applyMonotonicStreamUpdate(" in app_js
    assert "sendThreadSyncReq(" in app_js
    assert 'type === "thread/sync_res"' in app_js
    assert "mergeRemoteThreadSync(" in app_js
    assert "sendTaskSteer(" in app_js
    assert "peerSupportsSteer(" in app_js
    assert "updateAskBubbleInPlace(" in app_js
    assert "dataset.msgId" in app_js
    assert "payload.steer_missed === true" in app_js
    assert "convertUnackedSteersToQueued(" in app_js
    assert "promoteMissedSteerMessage(" in app_js
    assert 'workingCanSteer ? "Steer" : "Queue"' in app_js
    assert "askSendBtn.disabled = false;" in app_js
    assert "askInput.disabled = false;" in app_js
    assert "requestThreadSyncForActiveTarget(" in app_js


# ── 8. P0-6 & P0-8: Early Steer Buffer, Late Steer Missed, Flush Timer, Thinking & Caps ──


def test_early_steer_buffers_until_attach_active_runtime_and_refuses_after_detach(
    tmp_path: Path,
) -> None:
    """steer_active_turn buffers before attach_active_runtime, flushes on attach, stops after detach."""
    tm = ThreadManager(tmp_path / "early_steer.sqlite")
    tm.create_thread(thread_id="thr-early", title="Early steer")
    cancel_ev = threading.Event()
    tm.begin_active_turn("thr-early", msg_id="m-1", cancel_event=cancel_ev)

    # Steer & follow_up arrive BEFORE runtime attaches -> buffered, returns True!
    assert tm.steer_active_turn("thr-early", "First steer", mode="steer") is True
    assert tm.steer_active_turn("thr-early", "Second follow-up", mode="follow_up") is True

    delivered: list[tuple[str, str]] = []

    class _Rt:
        is_alive = True

        def steer(self, msg: str, timeout: float = 5.0) -> None:
            del timeout
            delivered.append(("steer", msg))

        def follow_up(self, msg: str, timeout: float = 5.0) -> None:
            del timeout
            delivered.append(("follow_up", msg))

        def abort(self) -> None:
            pass

    rt = _Rt()
    tm.attach_active_runtime("thr-early", rt)
    assert delivered == [("steer", "First steer"), ("follow_up", "Second follow-up")]

    # Detaching runtime on teardown prevents buffering onto a finishing turn.
    tm.attach_active_runtime("thr-early", None)
    assert tm.steer_active_turn("thr-early", "Too late", mode="steer") is False
    tm.end_active_turn("thr-early", msg_id="m-1")


def test_late_task_steer_emits_steer_missed_and_never_reveals_local_only(
    tmp_path: Path,
) -> None:
    """Late task/steer emits steer_missed=True + steer_id on idle thread, stays silent on local_only."""
    home_host, _home_phone, dev_host, dev_phone, _cert_host, cert_phone = (
        _setup_paired_host_and_phone(tmp_path)
    )
    tm = ThreadManager(tmp_path / "late_steer.sqlite")
    set_thread_manager(tm)

    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()
    add_space("vault", [str(vault_dir)], name="Vault", local_only=True, home=home_host)

    tm.create_thread(thread_id="thr-idle", title="Finished thread")
    tm.create_thread(thread_id="thr-vault-idle", title="Vault thread", space_id="vault")

    # 1. Steer arrives AFTER turn ended on normal thread -> emits steer_missed=True with steer_id!
    late_payload = build_a2a_task_steer(
        context_id="thr-idle",
        task_id="ask-ended-1",
        message="One more detail",
        mode="steer",
    )
    late_payload["steer_id"] = "st-late-77"
    late_env = build_envelope(
        msg_type="task/steer",
        payload=late_payload,
        device_cert=cert_phone,
        ttl_s=300,
    )
    gw_late = wrap_envelope(dev_phone.keys, dev_host.pubkey_hex, late_env)
    rep_late = process_gift_wrap_batch([gw_late], home=home_host, handle_remote_asks=True)
    assert rep_late.asks_steered == 0

    missed_updates = []
    for row in NetOutboxDB(home=home_host).pending_outbox():
        _s, raw = unwrap_gift_wrap(dev_phone.keys, Event.from_json(row["event_json"]))
        if raw["type"] == "task/update" and raw["payload"].get("steer_missed") is True:
            missed_updates.append(raw["payload"])
    assert len(missed_updates) == 1
    assert missed_updates[0]["request_id"] == "ask-ended-1"
    assert missed_updates[0]["context_id"] == "thr-idle"
    assert missed_updates[0]["steer_missed"] is True
    assert missed_updates[0]["steered"] is False
    assert missed_updates[0]["steer_id"] == "st-late-77"

    # 2. Steer on idle local_only thread MUST emit ZERO messages (never reveal existence)!
    before_count = len(NetOutboxDB(home=home_host).pending_outbox())
    vault_payload = build_a2a_task_steer(
        context_id="thr-vault-idle",
        task_id="ask-vault-ended",
        message="Probe vault",
        mode="steer",
    )
    vault_payload["steer_id"] = "st-vault-probe"
    vault_env = build_envelope(
        msg_type="task/steer",
        payload=vault_payload,
        device_cert=cert_phone,
        ttl_s=300,
    )
    gw_vault = wrap_envelope(dev_phone.keys, dev_host.pubkey_hex, vault_env)
    rep_vault = process_gift_wrap_batch([gw_vault], home=home_host, handle_remote_asks=True)
    assert rep_vault.asks_steered == 0
    assert len(NetOutboxDB(home=home_host).pending_outbox()) == before_count


def test_first_token_flush_trailing_timer_thinking_heartbeat_16k_cap_and_tool_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify immediate first-token flush, trailing timer, thinking heartbeat, 16K cap, tool labels."""
    # 1. Tool labels for spawn_worker (local + peer) & syke_remember
    assert _classify_tool_status("spawn_worker", {"task": "scan"}) == "Running background worker…"
    assert (
        _classify_tool_status(
            "spawn_worker",
            {"on_peer": "studio"},
            known_peers={"studio": "Studio"},
        )
        == "Asking Studio…"
    )
    assert (
        _classify_tool_status(
            "spawn_worker",
            {"on_peer": "unlisted-secret"},
            known_peers={"studio": "Studio"},
        )
        == "Asking paired peer…"
    )
    assert _classify_tool_status("syke_remember", {"content": "note"}) == "Saving note…"

    # 2. End-to-end streaming callback tests: thinking heartbeat, immediate first token, trailing flush, 16K cap
    home_host, _home_phone, _dev_host, dev_phone, _cert_host, _cert_phone = (
        _setup_paired_host_and_phone(tmp_path)
    )
    tm = ThreadManager(tmp_path / "stream_adv.sqlite")
    set_thread_manager(tm)
    sub = tm.event_bus.subscribe()
    assert sub is not None
    ev_q, _replay = sub

    big_tail = "X" * 17000

    def _adv_ask(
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
        del question, user_id, hop_count, visited_pubkeys, cancel_event, on_runtime_ready
        del sender_name, context_id, home
        assert callable(on_event)
        # Thinking events exceeding thinking_heartbeat_s -> emits "Thinking deeply…", NEVER leaks content!
        on_event(AskEvent(type="thinking", content="SECRET_THOUGHT_1"))
        time.sleep(0.06)
        on_event(AskEvent(type="thinking", content="SECRET_THOUGHT_2"))
        # Tool call immediately followed (0.005s later) by FIRST text token -> first token flushes immediately!
        on_event(AskEvent(type="tool_call", content="syke_remember", metadata={"input": {}}))
        time.sleep(0.005)
        on_event(AskEvent(type="text", content="First "))
        # Second token arrives immediately (within stream_interval_s=0.12s) -> buffered, then trailing timer flushes!
        on_event(AskEvent(type="text", content="second "))
        time.sleep(0.20)  # Let trailing flush timer fire!
        # Third huge token verifies 16000-char cap (not old 4000-char cap) without spilling task/update!
        on_event(AskEvent(type="text", content=big_tail))
        time.sleep(0.20)
        return {"ok": True, "answer": "Final answer complete.", "metadata": {}}

    monkeypatch.setattr("syke.net.sync._run_local_sidekick_ask", _adv_ask)

    env = ValidatedEnvelope(
        sender_pubkey=dev_phone.pubkey_hex,
        sender_name="Phone",
        envelope_id="env-adv-stream-1",
        msg_type="task/request",
        wire_type="task/request",
        proto="syke.protocol.v2",
        sent_at=int(time.time()),
        ttl_s=600,
        hop_count=1,
        visited_pubkeys=(),
        payload=build_a2a_task_request(
            task_id="ask-adv-1",
            question="Deep question",
            sender_name="Phone",
            context_id="thr-adv-1",
        ),
    )
    assert (
        execute_remote_ask_job(
            env,
            home=home_host,
            progress_min_interval_s=0.04,
            stream_interval_s=0.12,
            thinking_heartbeat_s=0.04,
            thread_manager=tm,
        )
        is True
    )

    updates: list[dict[str, Any]] = []
    for row in NetOutboxDB(home=home_host).pending_outbox():
        _s, raw = unwrap_gift_wrap(dev_phone.keys, Event.from_json(row["event_json"]))
        raw_str = json.dumps(raw)
        assert "SECRET_THOUGHT_1" not in raw_str
        assert "SECRET_THOUGHT_2" not in raw_str
        if raw["type"] == "task/update":
            updates.append(raw["payload"])

    statuses = [u["status"]["message"] for u in updates]
    assert "Thinking deeply…" in statuses
    text_updates = [u for u in updates if u.get("partial_text")]
    assert text_updates[0]["delta"] == "First "
    assert text_updates[0]["offset"] == 0
    # Trailing timer flushed "second " without waiting for a subsequent token!
    assert any(u.get("delta") == "second " for u in text_updates)
    # 16K cap holds far more than old 4000 cap, bounded cleanly at 16000!
    assert len(text_updates[-1]["partial_text"]) == 16000

    # Verify local SSE event_bus received both text+partial_text on turn_delta and text+answer on turn_done!
    bus_events: list[dict[str, Any]] = []
    while not ev_q.empty():
        item = ev_q.get_nowait()
        if item is not None:
            bus_events.append(item)
    tm.event_bus.unsubscribe(ev_q)
    assert any(
        e["type"] == "turn_status" and e["data"].get("status_message") == "Thinking deeply…"
        for e in bus_events
    )
    bus_deltas = [e["data"] for e in bus_events if e["type"] == "turn_delta"]
    assert bus_deltas and all("text" in d and "partial_text" in d for d in bus_deltas)
    bus_dones = [e["data"] for e in bus_events if e["type"] == "turn_done"]
    assert bus_dones and all("text" in d and "answer" in d for d in bus_dones)


def test_peer_card_and_peer_pong_advertise_v2_capabilities(tmp_path: Path) -> None:
    """peer/card and peer/pong advertise steer, threads, and streaming capabilities."""
    from syke.net.runtime import SykeNetRuntime

    home_host, _home_phone, dev_host, dev_phone, _cert_host, cert_phone = (
        _setup_paired_host_and_phone(tmp_path)
    )

    rt = SykeNetRuntime(user_id="tester", home=home_host)
    rt._queue_local_peer_card()

    card_caps: list[dict[str, Any]] = []
    for row in NetOutboxDB(home=home_host).pending_outbox():
        _s, raw = unwrap_gift_wrap(dev_phone.keys, Event.from_json(row["event_json"]))
        if raw["type"] == "peer/card":
            card_caps.append(raw["payload"].get("capabilities") or {})
    assert len(card_caps) == 1
    assert card_caps[0]["steer"] is True
    assert card_caps[0]["threads"] is True
    assert card_caps[0]["streaming"] is True
    assert card_caps[0]["remote_ask"] is True
    assert card_caps[0]["pages"] is True

    # Verify peer/pong ALSO advertises v2 capabilities so live pings never strip steer!
    ping_env = build_envelope(
        msg_type="peer/ping",
        payload={"ping_id": "ping-cap-1", "sent_ms": int(time.time() * 1000)},
        device_cert=cert_phone,
        ttl_s=120,
    )
    gw_ping = wrap_envelope(dev_phone.keys, dev_host.pubkey_hex, ping_env)
    rep = process_gift_wrap_batch([gw_ping], home=home_host)
    assert rep.pings_answered == 1

    pong_caps: list[dict[str, Any]] = []
    for row in NetOutboxDB(home=home_host).pending_outbox():
        _s, raw = unwrap_gift_wrap(dev_phone.keys, Event.from_json(row["event_json"]))
        if raw["type"] == "peer/pong" and raw["payload"].get("ping_id") == "ping-cap-1":
            pong_caps.append(raw["payload"].get("capabilities") or {})
    assert len(pong_caps) == 1
    assert pong_caps[0]["steer"] is True
    assert pong_caps[0]["threads"] is True
    assert pong_caps[0]["streaming"] is True
