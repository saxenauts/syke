"""Step 1 tests: mixed-timestamp peer sync, Cold->Warm->Hot prompt cache, pending overlay, streaming & cancel."""

from __future__ import annotations

import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from nostr_sdk import Event, Keys

from syke.control import admit_record, write_receipt
from syke.db import SykeDB
from syke.llm.backends import AskEvent
from syke.llm.backends import pi_ask as pi_ask_module
from syke.llm.pi_client import PiCycleResult
from syke.memory.memex import update_memex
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
from syke.net.peer_state import PeerStateDB, read_paired_peers_readonly
from syke.net.protocol import (
    ValidatedEnvelope,
    build_a2a_task_request,
    build_envelope,
    unwrap_gift_wrap,
    wrap_envelope,
)
from syke.net.runtime import (
    PEER_NOTE_SUMMARY_CHAR_LIMIT,
    compute_local_evidence_watermark,
    emit_post_synthesis_peer_note,
)
from syke.net.sync import (
    execute_remote_ask_job,
    process_gift_wrap_batch,
)
from syke.runtime import workspace as workspace_module
from syke.runtime.prompt_context import build_prompt
from syke.runtime.self_view import build_live_telemetry, build_self_view, build_static_contract

USER_ID = "step1-user"
NOW_1 = "2026-12-17 14:00 UTC (UTC+0)"
NOW_2 = "2026-12-17 14:05 UTC (UTC+0)"


def _open_workspace(tmp_path: Path) -> tuple[SykeDB, Path, Path]:
    workspace = tmp_path / "workspace"
    sessions = tmp_path / "control" / "sessions"
    workspace.mkdir(parents=True, exist_ok=True)
    sessions.mkdir(parents=True, exist_ok=True)
    return SykeDB(workspace / "syke.db", user_id=USER_ID), workspace, sessions


def _setup_paired_host_and_clients(
    tmp_path: Path,
) -> tuple[Path, Path, Path, Any, Any, Any, str, str, str]:
    """Create owner host + client device + third device all signed by owner."""
    home_host = tmp_path / "host"
    home_client = tmp_path / "client"
    home_other = tmp_path / "other"

    ensure_owner_host_initialized(home=home_host)
    owner = load_or_create_owner_identity(home=home_host)
    dev_host = load_or_create_device_identity(home=home_host, device_name="workstation")
    dev_client = load_or_create_device_identity(home=home_client, device_name="Phone")
    dev_other = load_or_create_device_identity(home=home_other, device_name="other-box")

    host_state = load_devices_state(home=home_host)
    host_state["this_device"]["name"] = "workstation"
    save_devices_state(host_state, home=home_host)
    cert_host = str(host_state["this_device"]["cert_json"])

    cert_client = sign_device_cert(
        owner,
        device_pubkey_hex=dev_client.pubkey_hex,
        device_name="Phone",
        device_os="Android",
    )
    cert_other = sign_device_cert(
        owner,
        device_pubkey_hex=dev_other.pubkey_hex,
        device_name="other-box",
        device_os="Linux",
    )

    register_paired_peer(
        peer_pubkey=dev_client.pubkey_hex,
        peer_name="Phone",
        peer_os="Android",
        cert_json=cert_client,
        home=home_host,
    )
    register_paired_peer(
        peer_pubkey=dev_other.pubkey_hex,
        peer_name="other-box",
        peer_os="Linux",
        cert_json=cert_other,
        home=home_host,
    )

    save_devices_state(
        {
            "owner_pubkey": owner.pubkey_hex,
            "is_owner_host": False,
            "this_device": {
                "pubkey": dev_client.pubkey_hex,
                "name": "Phone",
                "os": "Android",
                "cert_json": cert_client,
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
        home=home_client,
    )

    return (
        home_host,
        home_client,
        home_other,
        dev_host,
        dev_client,
        dev_other,
        cert_host,
        cert_client,
        cert_other,
    )


# ── 1. Peer-Sync Mixed-Timestamp Watermark & Enriched Summary ────────────────


def test_mixed_iso_and_sqlite_timestamps_advance_watermark_and_sort_chronologically(
    tmp_path: Path,
) -> None:
    """Regression test: ISO 'T' timestamps must never shadow newer SQLite space timestamps."""

    class _FakeDB:
        def __init__(self, path: Path) -> None:
            self.conn = sqlite3.connect(str(path))
            self.conn.execute(
                "CREATE TABLE memories (id TEXT, content TEXT, created_at TEXT, updated_at TEXT)"
            )
            self.conn.commit()

    db = _FakeDB(tmp_path / "syke.db")
    db.conn.execute(
        "INSERT INTO memories VALUES (?, ?, ?, ?)",
        (
            "iso-older",
            "Morning ISO memory",
            "2026-12-17T15:11:11+00:00",
            "2026-12-17T15:11:11+00:00",
        ),
    )
    db.conn.commit()

    wm1, sum1 = compute_local_evidence_watermark(db, USER_ID)
    assert wm1
    assert "Morning ISO memory" in sum1

    # Add a 6h45m NEWER memory with SQLite space format (' ' < 'T' in ASCII!)
    db.conn.execute(
        "INSERT INTO memories VALUES (?, ?, ?, ?)",
        ("sqlite-newer", "Evening SQLite memory", "2026-12-17 21:56:09", "2026-12-17 21:56:09"),
    )
    db.conn.commit()

    wm2, sum2 = compute_local_evidence_watermark(db, USER_ID)
    assert wm2 != wm1, "Watermark froze on mixed ISO/SQLite timestamps"
    assert sum2.index("Evening SQLite memory") < sum2.index("Morning ISO memory")

    # Add an even newer memory with a non-UTC offset (15:00 -08:00 == 23:00 UTC)
    db.conn.execute(
        "INSERT INTO memories VALUES (?, ?, ?, ?)",
        (
            "tz-newest",
            "Late offset memory",
            "2026-12-17T15:00:00-08:00",
            "2026-12-17T15:00:00-08:00",
        ),
    )
    db.conn.commit()

    wm3, sum3 = compute_local_evidence_watermark(db, USER_ID)
    assert wm3 != wm2
    assert sum3.index("Late offset memory") < sum3.index("Evening SQLite memory")

    # Determinism check (INV-1 zero echo when DB hasn't changed)
    wm3_repeat, sum3_repeat = compute_local_evidence_watermark(db, USER_ID)
    assert wm3_repeat == wm3
    assert sum3_repeat == sum3
    db.conn.close()


def test_peer_note_summary_includes_up_to_10_memories_and_caps_cleanly(tmp_path: Path) -> None:
    """Up to 10 recent memories included (capped <= 1,800 chars), preserving INV-1 isolation."""
    home_a = tmp_path / "node_a"
    ensure_owner_host_initialized(home=home_a)
    owner = load_or_create_owner_identity(home=home_a)
    peer_pk = Keys.generate().public_key().to_hex()
    cert_b = sign_device_cert(
        owner, device_pubkey_hex=peer_pk, device_name="node-b", device_os="Linux"
    )
    register_paired_peer(
        peer_pubkey=peer_pk,
        peer_name="node-b",
        peer_os="Linux",
        cert_json=cert_b,
        home=home_a,
    )

    class _FakeDB:
        def __init__(self, path: Path) -> None:
            self.conn = sqlite3.connect(str(path))
            self.conn.execute(
                "CREATE TABLE memories (id TEXT, content TEXT, created_at TEXT, updated_at TEXT)"
            )
            self.conn.commit()

    db = _FakeDB(tmp_path / "local.db")
    for idx in range(15):
        ts = f"2026-12-17 {10 + idx // 6:02d}:{(idx % 6) * 10:02d}:00"
        updated = None if idx == 14 else ts  # Newest row has NULL updated_at, valid created_at
        db.conn.execute(
            "INSERT INTO memories VALUES (?, ?, ?, ?)",
            (
                f"topic-{idx:02d}",
                f"Summary detail for topic {idx:02d} " + ("alpha " * 30),
                ts,
                updated,
            ),
        )
    db.conn.commit()

    wm, summary = compute_local_evidence_watermark(db, USER_ID)
    assert wm
    assert len(summary) <= PEER_NOTE_SUMMARY_CHAR_LIMIT
    assert len(summary) > 600  # Much richer than old 480-char cap
    assert "topic-14" in summary
    assert "topic-05" in summary
    assert "topic-00" not in summary
    assert summary.index("topic-14") < summary.index("topic-13")

    emitted = emit_post_synthesis_peer_note(db, USER_ID, {"status": "completed"}, home=home_a)
    assert emitted is True
    # Repeating without local DB changes emits nothing (anti-echo)
    assert emit_post_synthesis_peer_note(db, USER_ID, {"status": "completed"}, home=home_a) is False
    assert not (home_a / ".syke" / "control").exists()
    db.conn.close()


# ── 2. Cold -> Warm -> Hot Cache-Pure Prompts & Read-Only Self-View ──────────


def test_static_contract_is_cache_pure_across_workspace_and_session_changes(
    tmp_path: Path,
) -> None:
    """Static contract contains zero byte sizes, counts, timestamps, or Latest ask UUIDs."""
    db, workspace, sessions = _open_workspace(tmp_path)
    update_memex(db, USER_ID, "## Active\n- Cache stability test")
    (workspace / "OPERATING.md").write_text("Initial operating notes.\n", encoding="utf-8")

    static_before = build_static_contract(
        db,
        USER_ID,
        workspace_root=workspace,
        session_dir=sessions,
        home=tmp_path,
    )

    # Mutate workspace sizes, OPERATING.md, graph memory counts, and ask session files
    (workspace / "notes.txt").write_text("X" * 8192, encoding="utf-8")
    (workspace / "OPERATING.md").write_text(
        "Updated longer operating notes.\n" * 50, encoding="utf-8"
    )
    db.conn.execute(
        "INSERT INTO memories (id, user_id, content, created_at, updated_at) "
        "VALUES ('m1', ?, 'New memory row', '2026-12-17T10:00:00Z', '2026-12-17T10:00:00Z')",
        (USER_ID,),
    )
    db.conn.commit()
    (sessions / "2026-12-17T12-00-00_ask-uuid-123.jsonl").write_text(
        '{"type":"session","version":3,"id":"ask-uuid-123","timestamp":"2026-12-17T12:00:00+00:00"}\n'
        '{"type":"session_info","id":"n1","timestamp":"2026-12-17T12:00:00+00:00","name":"syke:ask:ask-uuid-123"}\n',
        encoding="utf-8",
    )

    static_after = build_static_contract(
        db,
        USER_ID,
        workspace_root=workspace,
        session_dir=sessions,
        home=tmp_path,
    )
    assert static_before == static_after

    for forbidden_volatile in (
        "Sizes:",
        "Workspace top level:",
        "Latest ask",
        "- Now:",
        "Needs attention",
    ):
        assert forbidden_volatile not in static_after

    live = build_live_telemetry(
        db,
        USER_ID,
        workspace_root=workspace,
        session_dir=sessions,
        home=tmp_path,
    )
    assert live.startswith("# Live state")
    assert "Sizes: workspace" in live
    assert "- Now: 1 memories, 0 links." in live
    assert "Latest ask ask-uuid-123" in live
    db.close()


def test_prompt_ordering_and_remote_readonly_accuracy(tmp_path: Path) -> None:
    """Verify Cold->Warm->Hot ordering, remote_readonly slimming, and zero write contradictions."""
    db, workspace, sessions = _open_workspace(tmp_path)
    update_memex(db, USER_ID, "## Projects\n- Universal interactive harness")
    (workspace / "OPERATING.md").write_text(
        "WAKE_OPS_INTERNAL_PROCEDURE\n" + ("detailed wake step\n" * 600),
        encoding="utf-8",
    )

    # 1. Synthesis wake: Static contract -> Operating notes -> MEMEX -> Live state -> This run
    synth = build_prompt(
        workspace,
        db=db,
        user_id=USER_ID,
        now=NOW_1,
        home=tmp_path,
        context="synthesis",
        session_dir=sessions,
        operation_id="wake-1",
    )
    synth_sections = [
        "# Self-observation",
        "# Operating notes",
        "# MEMEX",
        "# Live state",
        "# This run",
    ]
    assert all(s in synth for s in synth_sections)
    assert [synth.index(s) for s in synth_sections] == sorted(
        synth.index(s) for s in synth_sections
    )

    # 2. Local ask: Static contract -> MEMEX -> Operating notes -> Live state -> This run
    local_1 = build_prompt(
        workspace,
        db=db,
        user_id=USER_ID,
        now=NOW_1,
        home=tmp_path,
        context="ask",
        session_dir=sessions,
        operation_id="ask-1",
        answer_obligation="First question?",
    )
    local_2 = build_prompt(
        workspace,
        db=db,
        user_id=USER_ID,
        now=NOW_2,
        home=tmp_path,
        context="ask",
        session_dir=sessions,
        operation_id="ask-2",
        answer_obligation="Second question?",
    )
    local_sections = [
        "# Self-observation",
        "# MEMEX",
        "# Operating notes",
        "# Live state",
        "# This run",
    ]
    assert [local_1.index(s) for s in local_sections] == sorted(
        local_1.index(s) for s in local_sections
    )
    # Prefix before # Live state is byte-for-byte identical across consecutive asks!
    prefix_1 = local_1[: local_1.index("# Live state")]
    prefix_2 = local_2[: local_2.index("# Live state")]
    assert prefix_1 == prefix_2
    assert local_1.index("# MEMEX") < local_1.index(NOW_1)
    assert local_1.index("# MEMEX") < local_1.index("ask-1")
    assert local_1.index("# MEMEX") < local_1.index("First question?")

    # 3. Remote read-only ask: Static contract -> MEMEX -> This run (omits OPERATING.md + Live state!)
    remote = build_prompt(
        workspace,
        db=db,
        user_id=USER_ID,
        now=NOW_1,
        home=tmp_path,
        context="ask",
        session_dir=sessions,
        operation_id="remote-1",
        answer_obligation="What's next?",
        remote_readonly=True,
        hop_count=1,
        sender_name="Phone",
    )
    assert (
        remote.index("# Self-observation")
        < remote.index("# MEMEX")
        < remote.index("# Operating notes")
        < remote.index("# This run")
    )
    assert "WAKE_OPS_INTERNAL_PROCEDURE" in remote
    assert "# Live state" not in remote
    assert "Sizes: workspace" not in remote
    assert "Workspace top level:" not in remote
    assert "- Device: Phone" in remote
    assert len(remote) < len(local_1)  # Live telemetry still omitted on remote asks

    # Must NEVER contain write/network contradictions in remote_readonly mode
    for contradiction in (
        "- Writable:",
        "your workspace: work here",
        "syke.db and its -wal and -shm files can be written",
        "Read and write it with sqlite3",
        "Outbound network is open.",
    ):
        assert contradiction not in remote

    # Also verify build_self_view(..., remote_readonly=True) directly
    ro_view = build_self_view(
        db,
        USER_ID,
        workspace_root=workspace,
        session_dir=sessions,
        home=tmp_path,
        remote_readonly=True,
        include_live_telemetry=False,
    )
    assert "Read-only mode" in ro_view
    assert "Outbound network is disabled" in ro_view
    assert "Outbound network is open." not in ro_view
    db.close()


def test_universal_neutral_peer_awareness_and_zero_hardcoded_personal_names(
    tmp_path: Path,
) -> None:
    """Structural OSS-neutrality checks; zero peer clutter on 1-machine+1-phone; dynamic peer list when paired."""
    repo_root = Path(__file__).resolve().parents[1]
    structural_leak_patterns = (
        r"(?:/Users/[A-Za-z0-9._-]+/|/home/[A-Za-z0-9._-]+/|C:\\Users\\[A-Za-z0-9._-]+\\)",
        r"[A-Za-z0-9._%+-]+@gmail\.com\b",
        r"\.vps\.[a-z0-9.-]+",
        (
            r"\b(?!127\.0\.0\.1\b|0\.0\.0\.0\b|10\.\d+\.\d+\.\d+\b|"
            r"192\.168\.\d+\.\d+\b|172\.(?:1[6-9]|2\d|3[01])\.\d+\.\d+\b|"
            r"169\.254\.\d+\.\d+\b)"
            r"(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}"
            r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\b"
        ),
        r"\bssh\s+[A-Za-z0-9._-]+@[A-Za-z0-9._-]+",
        r"""--on\s+(?!<peer>\b|auto\b|peer\b|\[|\{|["'$%])[A-Za-z0-9._-]+""",
    )
    for rel_path in (
        "syke/runtime/prompt_context.py",
        "syke/runtime/self_view.py",
        "syke/net/runtime.py",
        "syke/net/peer_state.py",
        "syke/net/sync.py",
        "syke/net/outbox.py",
        "syke/llm/backends/pi_ask.py",
    ):
        src = (repo_root / rel_path).read_text(encoding="utf-8")
        for pat in structural_leak_patterns:
            assert not re.search(pat, src, flags=re.IGNORECASE), (
                f"OSS-neutrality leak {pat!r} found in {rel_path}"
            )

    db, workspace, sessions = _open_workspace(tmp_path)
    update_memex(db, USER_ID, "## Now\n- Testing peer awareness")

    # Case A: Unpaired single machine -> ZERO peer clutter, zero files created in home
    empty_home = tmp_path / "unpaired_home"
    empty_home.mkdir()
    prompt_unpaired = build_prompt(
        workspace,
        db=db,
        user_id=USER_ID,
        now=NOW_1,
        home=empty_home,
        context="ask",
        session_dir=sessions,
        remote_readonly=True,
        hop_count=1,
        answer_obligation="Hello",
    )
    assert "Paired peers:" not in prompt_unpaired
    assert "syke ask --on <peer>" not in prompt_unpaired
    assert list(empty_home.rglob("*")) == []  # Strictly read-only

    # Case B: 1 laptop + 1 phone default (phone is non-askable client) -> ZERO peer clutter
    phone_only_home = tmp_path / "phone_only_home"
    ensure_owner_host_initialized(home=phone_only_home)
    owner = load_or_create_owner_identity(home=phone_only_home)
    phone_pk = "a" * 64
    phone_cert = sign_device_cert(
        owner, device_pubkey_hex=phone_pk, device_name="Phone", device_os="iOS"
    )
    register_paired_peer(
        peer_pubkey=phone_pk,
        peer_name="Phone",
        peer_os="iOS",
        cert_json=phone_cert,
        home=phone_only_home,
    )
    assert read_paired_peers_readonly(home=phone_only_home, askable_only=True) == []
    prompt_phone_only = build_prompt(
        workspace,
        db=db,
        user_id=USER_ID,
        now=NOW_1,
        home=phone_only_home,
        context="ask",
        session_dir=sessions,
        remote_readonly=True,
        hop_count=1,
        sender_name="Phone",
        answer_obligation="Status?",
    )
    assert "Paired peers:" not in prompt_phone_only
    assert "syke ask --on <peer>" not in prompt_phone_only

    # Case C: Paired sibling machines (one awake, one asleep) -> dynamic 1-line list + neutral hint
    ws_pk = "1" * 64
    dev_pk = "2" * 64
    register_paired_peer(
        peer_pubkey=ws_pk,
        peer_name="workstation",
        peer_os="Linux",
        cert_json=sign_device_cert(
            owner, device_pubkey_hex=ws_pk, device_name="workstation", device_os="Linux"
        ),
        home=phone_only_home,
    )
    register_paired_peer(
        peer_pubkey=dev_pk,
        peer_name="dev-box",
        peer_os="Windows",
        cert_json=sign_device_cert(
            owner, device_pubkey_hex=dev_pk, device_name="dev-box", device_os="Windows"
        ),
        home=phone_only_home,
    )
    ps = PeerStateDB(home=phone_only_home)
    now_ts = int(time.time())
    ps.upsert_peer_card(
        peer_pubkey=ws_pk,
        peer_name="workstation",
        os_name="Linux",
        capabilities={"remote_ask": True},
        last_seen_at=now_ts - 120,
    )
    ps.upsert_peer_card(
        peer_pubkey=dev_pk,
        peer_name="dev-box",
        os_name="Windows",
        capabilities={"remote_ask": True},
        last_seen_at=now_ts - 7200,
    )

    for ro_flag in (False, True):
        prompt_multi = build_prompt(
            workspace,
            db=db,
            user_id=USER_ID,
            now=NOW_1,
            home=phone_only_home,
            context="ask",
            session_dir=sessions,
            remote_readonly=ro_flag,
            hop_count=1,
            answer_obligation="Check sibling",
        )
        assert "- Paired peers: workstation (awake), dev-box (asleep)." in prompt_multi
        assert "syke ask --on <peer>" in prompt_multi
        assert "mesh/peers/" in prompt_multi

    # Case D: Hop 2 remote ask suppresses delegation command to prevent loops
    prompt_hop2 = build_prompt(
        workspace,
        db=db,
        user_id=USER_ID,
        now=NOW_1,
        home=phone_only_home,
        context="ask",
        session_dir=sessions,
        remote_readonly=True,
        hop_count=2,
        answer_obligation="Second hop",
    )
    assert "- Paired peers: workstation (awake), dev-box (asleep)." in prompt_hop2
    assert "syke ask --on <peer>" not in prompt_hop2
    db.close()


# ── 3. Immediate pending_records() Read Overlay ──────────────────────────────


def test_pending_records_overlay_at_tail_of_ask_prompt_and_omitted_when_empty(
    tmp_path: Path,
) -> None:
    """Unacknowledged control/records/ appear at the tail of ask prompts immediately."""
    db, workspace, sessions = _open_workspace(tmp_path)
    control_dir = sessions.parent
    update_memex(db, USER_ID, "## Projects\n- Syke")

    # 1. Empty control/records -> omitted completely
    empty_prompt = build_prompt(
        workspace,
        db=db,
        user_id=USER_ID,
        now=NOW_1,
        home=tmp_path,
        context="ask",
        session_dir=sessions,
        remote_readonly=True,
        answer_obligation="Any recent updates?",
    )
    assert "# Recent notes (since last wake)" not in empty_prompt

    # 2. Admit two records -> immediately visible at TAIL of both local & remote ask prompts
    rec1 = admit_record(
        control_dir,
        "Deployed worker v4 to staging",
        received_at_override="2026-12-17T13:55:00+00:00",
    )
    rec2 = admit_record(
        control_dir,
        "Database port changed to 5433",
        received_at_override="2026-12-17T13:58:00+00:00",
    )

    for ro_flag in (False, True):
        prompt = build_prompt(
            workspace,
            db=db,
            user_id=USER_ID,
            now=NOW_1,
            home=tmp_path,
            context="ask",
            session_dir=sessions,
            remote_readonly=ro_flag,
            answer_obligation="What port is the database on?",
        )
        assert "# Recent notes (since last wake)" in prompt
        assert "Deployed worker v4 to staging" in prompt
        assert "Database port changed to 5433" in prompt
        # Strictly at the TAIL after MEMEX and # This run
        assert prompt.index("# MEMEX") < prompt.index("# This run")
        assert prompt.index("# This run") < prompt.index("# Recent notes (since last wake)")

    # 3. Acknowledge rec1 in a completed wake receipt -> only rec2 remains
    write_receipt(
        control_dir,
        {
            "id": "wake-ack-1",
            "started_at": "2026-12-17T13:56:00+00:00",
            "completed_at": "2026-12-17T13:57:00+00:00",
            "status": "completed",
            "acknowledged_record_ids": [rec1],
        },
    )
    after_ack1 = build_prompt(
        workspace,
        db=db,
        user_id=USER_ID,
        now=NOW_2,
        home=tmp_path,
        context="ask",
        session_dir=sessions,
        remote_readonly=True,
        answer_obligation="Updates?",
    )
    assert "Deployed worker v4 to staging" not in after_ack1
    assert "Database port changed to 5433" in after_ack1

    # 4. Acknowledge rec2 -> overlay disappears again
    write_receipt(
        control_dir,
        {
            "id": "wake-ack-2",
            "started_at": "2026-12-17T13:59:00+00:00",
            "completed_at": "2026-12-17T14:00:00+00:00",
            "status": "completed",
            "acknowledged_record_ids": [rec2],
        },
    )
    after_ack2 = build_prompt(
        workspace,
        db=db,
        user_id=USER_ID,
        now=NOW_2,
        home=tmp_path,
        context="ask",
        session_dir=sessions,
        remote_readonly=True,
        answer_obligation="Updates?",
    )
    assert "# Recent notes (since last wake)" not in after_ack2

    # 5. Bounding check: 25 long records -> capped cleanly to <= 15 records and <= 3KB, newest kept
    for i in range(25):
        admit_record(
            control_dir,
            f"Record #{i:02d} " + ("detail " * 40),
            received_at_override=f"2026-12-17T15:{i:02d}:00+00:00",
        )
    bounded = build_prompt(
        workspace,
        db=db,
        user_id=USER_ID,
        now=NOW_2,
        home=tmp_path,
        context="ask",
        session_dir=sessions,
        remote_readonly=True,
        answer_obligation="Latest?",
    )
    overlay = bounded[bounded.index("# Recent notes (since last wake)") :]
    assert len(overlay) <= 3200
    assert "Record #24" in overlay
    assert "Record #00" not in overlay
    db.close()


# ── 4. Throttled Live Progress Updates & Real task/cancel ────────────────────


def test_remote_ask_throttled_progress_updates_no_secret_or_cot_leaks(
    tmp_path: Path, monkeypatch
) -> None:
    """sync.py emits coalesced safe task/update progress without leaking secrets/args/CoT."""
    (
        home_host,
        _home_client,
        _home_other,
        _dev_host,
        dev_client,
        _dev_other,
        _cert_host,
        _cert_client,
        _cert_other,
    ) = _setup_paired_host_and_clients(tmp_path)

    captured: dict[str, Any] = {}

    def _fake_ask(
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
        del question, user_id, hop_count, visited_pubkeys, cancel_event, on_runtime_ready, home
        captured["sender_name"] = sender_name
        captured["context_id"] = context_id
        assert callable(on_event)

        # 1. Chain-of-thought must NEVER be emitted or leaked
        on_event(AskEvent(type="thinking", content="SECRET_COT_DO_NOT_LEAK sk-secret-999"))

        # 2. First tool call emits safe status without leaking raw SQL/secrets
        on_event(
            AskEvent(
                type="tool_call",
                content="bash",
                metadata={
                    "input": {
                        "command": "sqlite3 syke.db \"SELECT * FROM memories WHERE content LIKE '%TOP_SECRET_TOKEN%'\""
                    }
                },
            )
        )

        # 3. Rapid burst of 20 events within throttle window -> coalesced!
        for _ in range(20):
            on_event(
                AskEvent(
                    type="tool_call",
                    content="read",
                    metadata={"input": {"path": "/home/alice/private_payroll_2026.csv"}},
                )
            )

        # 4. After throttle interval -> paired peer consultation without leaking question args
        time.sleep(0.14)
        on_event(
            AskEvent(
                type="tool_call",
                content="bash",
                metadata={"input": {"command": 'syke ask --on other-box "PRIVATE_ARG_SECRET_42"'}},
            )
        )

        # 4b. Unknown/injected --on token must fall back to generic "Checking paired peer…"
        time.sleep(0.14)
        on_event(
            AskEvent(
                type="tool_call",
                content="bash",
                metadata={"input": {"command": 'syke ask --on SECRET_EXFIL_PEER "probe"'}},
            )
        )

        # 5. After throttle interval -> text streaming includes partial_text preview
        time.sleep(0.14)
        on_event(AskEvent(type="text", content="Final answer preview."))

        return {
            "ok": True,
            "answer": "Final answer preview.",
            "metadata": {"context_id": context_id},
        }

    monkeypatch.setattr("syke.net.sync._run_local_sidekick_ask", _fake_ask)

    req_payload = build_a2a_task_request(
        task_id="req-stream-1",
        question="Summarize status",
        sender_name="Phone",
        context_id="thread-42",
    )
    env = ValidatedEnvelope(
        sender_pubkey=dev_client.pubkey_hex,
        sender_name="Phone",
        envelope_id="env-stream-1",
        msg_type="task/request",
        wire_type="task/request",
        proto="syke.protocol.v2",
        sent_at=int(time.time()),
        ttl_s=600,
        hop_count=1,
        visited_pubkeys=(),
        payload=req_payload,
    )

    pokes = 0

    def _poke() -> None:
        nonlocal pokes
        pokes += 1

    assert (
        execute_remote_ask_job(
            env,
            home=home_host,
            on_outbox_ready=_poke,
            progress_min_interval_s=0.1,
        )
        is True
    )
    assert captured["sender_name"] == "Phone"
    assert captured["context_id"] == "thread-42"
    assert pokes >= 3

    outbox_rows = NetOutboxDB(home=home_host).pending_outbox()
    updates: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []
    for row in outbox_rows:
        _sender, raw_env = unwrap_gift_wrap(dev_client.keys, Event.from_json(row["event_json"]))
        if raw_env["type"] == "task/update":
            updates.append(raw_env["payload"])
        elif raw_env["type"] == "task/result":
            results.append(raw_env["payload"])

    # 24 raw events coalesced into initial ACK + 4 throttled progress updates (never 20+!)
    assert 4 <= len(updates) <= 6
    messages = [str(u["status"]["message"]) for u in updates]
    assert any("thinking" in m.lower() for m in messages)
    assert "Searching memory…" in messages
    assert "Checking other-box…" in messages
    assert "Checking paired peer…" in messages
    assert any(u.get("partial_text") == "Final answer preview." for u in updates)

    # Zero leaks of secrets, raw tool arguments, filenames, unknown peer tokens, or CoT
    serialized_updates = str(updates)
    for forbidden in (
        "SECRET_COT_DO_NOT_LEAK",
        "sk-secret-999",
        "TOP_SECRET_TOKEN",
        "private_payroll_2026.csv",
        "PRIVATE_ARG_SECRET_42",
        "SECRET_EXFIL_PEER",
        "SELECT *",
    ):
        assert forbidden not in serialized_updates

    assert len(results) == 1
    assert results[0]["ok"] is True
    assert results[0]["context_id"] == "thread-42"
    assert results[0]["metadata"]["context_id"] == "thread-42"


def test_remote_ask_task_cancel_aborts_active_runtime_and_enforces_authorization(
    tmp_path: Path, monkeypatch
) -> None:
    """Authorized task/cancel aborts running runtime and emits exactly one state='canceled' result."""
    (
        home_host,
        home_client,
        _home_other,
        dev_host,
        dev_client,
        dev_other,
        _cert_host,
        cert_client,
        cert_other,
    ) = _setup_paired_host_and_clients(tmp_path)

    started_event = threading.Event()
    aborted_event = threading.Event()

    class _MockRunningRuntime:
        def abort(self) -> None:
            aborted_event.set()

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
        del question, user_id, hop_count, visited_pubkeys, on_event, sender_name, context_id, home
        rt = _MockRunningRuntime()
        assert callable(on_runtime_ready)
        assert isinstance(cancel_event, threading.Event)
        on_runtime_ready(rt)
        started_event.set()
        # Wait until cancel arrives
        cancel_event.wait(timeout=5.0)
        on_runtime_ready(None)
        if cancel_event.is_set():
            return {
                "ok": False,
                "canceled": True,
                "error": "Canceled",
                "metadata": {"canceled": True},
            }
        return {"ok": True, "answer": "Should not complete", "metadata": {}}

    monkeypatch.setattr("syke.net.sync._run_local_sidekick_ask", _blocking_ask)

    task_id = "req-cancel-1"
    req_env = ValidatedEnvelope(
        sender_pubkey=dev_client.pubkey_hex,
        sender_name="Phone",
        envelope_id="env-req-cancel-1",
        msg_type="task/request",
        wire_type="task/request",
        proto="syke.protocol.v2",
        sent_at=int(time.time()),
        ttl_s=600,
        hop_count=1,
        visited_pubkeys=(),
        payload=build_a2a_task_request(
            task_id=task_id,
            question="Long running search",
            sender_name="Phone",
            context_id="thread-cancel",
        ),
    )

    worker = threading.Thread(
        target=execute_remote_ask_job,
        kwargs={"validated": req_env, "home": home_host},
        daemon=True,
    )
    worker.start()
    assert started_event.wait(timeout=3.0)

    # 1. Unauthorized third peer attempting task/cancel MUST be rejected
    unauth_cancel = build_envelope(
        msg_type="task/cancel",
        payload={"id": task_id, "request_id": task_id},
        device_cert=cert_other,
        ttl_s=300,
    )
    gw_unauth = wrap_envelope(dev_other.keys, dev_host.pubkey_hex, unauth_cancel)
    rep_unauth = process_gift_wrap_batch([gw_unauth], home=home_host, handle_remote_asks=True)
    assert rep_unauth.asks_canceled == 0
    assert not aborted_event.is_set()
    assert worker.is_alive()

    # 2. Authorized original sender sends task/cancel -> aborts runtime & emits canceled task/result
    auth_cancel = build_envelope(
        msg_type="task/cancel",
        payload={"jsonrpc": "2.0", "method": "tasks/cancel", "params": {"id": task_id}},
        device_cert=cert_client,
        ttl_s=300,
    )
    gw_auth = wrap_envelope(dev_client.keys, dev_host.pubkey_hex, auth_cancel)
    rep_auth = process_gift_wrap_batch([gw_auth], home=home_host, handle_remote_asks=True)
    assert rep_auth.asks_canceled == 1
    assert aborted_event.wait(timeout=2.0)

    worker.join(timeout=3.0)
    assert not worker.is_alive()

    # Verify DB state and exactly ONE canceled task/result in outbox
    host_job = NetOutboxDB(home=home_host).get_remote_job(task_id)
    assert host_job is not None
    assert host_job["status"] == "canceled"

    result_events: list[Event] = []
    result_payloads: list[dict[str, Any]] = []
    for row in NetOutboxDB(home=home_host).pending_outbox():
        evt = Event.from_json(row["event_json"])
        _sender, raw_env = unwrap_gift_wrap(dev_client.keys, evt)
        if raw_env["type"] == "task/result":
            result_events.append(evt)
            result_payloads.append(raw_env["payload"])

    assert len(result_payloads) == 1
    res = result_payloads[0]
    assert res["ok"] is False
    assert res["state"] == "canceled"
    assert res["task"]["status"]["state"] == "canceled"
    assert res["context_id"] == "thread-cancel"
    assert res["metadata"]["context_id"] == "thread-cancel"

    # Client processing the canceled task/result transitions its outbound job to 'canceled'
    client_outbox = NetOutboxDB(home=home_client)
    client_outbox.create_outbound_job(
        job_id=task_id,
        target_pubkey=dev_host.pubkey_hex,
        target_name="workstation",
        question="Long running search",
    )
    process_gift_wrap_batch(result_events, home=home_client)
    client_job = client_outbox.get_remote_job(task_id)
    assert client_job is not None
    assert client_job["status"] == "canceled"


def test_pi_ask_passes_ask_thinking_level_and_honors_cancel_event(
    tmp_path: Path, monkeypatch
) -> None:
    """pi_ask defaults to heavy ('high') reasoning, supports switching, and stops on cancel_event."""
    db, workspace, sessions = _open_workspace(tmp_path)
    monkeypatch.setattr(workspace_module, "WORKSPACE_ROOT", workspace)
    monkeypatch.setattr(workspace_module, "SESSIONS_DIR", sessions)
    monkeypatch.setattr(pi_ask_module, "get_selected_sources", lambda _uid: ())
    monkeypatch.setattr(
        "syke.runtime.prompt_context.build_prompt",
        lambda *_a, **_kw: "prompt",
    )

    # 1. Pre-set cancel_event short-circuits before starting any runtime
    started = False

    def _never_start(**_kwargs):
        nonlocal started
        started = True
        raise AssertionError("Runtime must not start when already canceled")

    monkeypatch.setattr("syke.runtime.start_pi_runtime", _never_start)
    pre_cancel = threading.Event()
    pre_cancel.set()
    ans, meta = pi_ask_module.pi_ask(db, USER_ID, "hello", cancel_event=pre_cancel)
    assert started is False
    assert ans == "Canceled."
    assert meta["canceled"] is True
    assert meta["state"] == "canceled"

    # 2. Thinking level defaults to heavy ('high') and mid-flight cancel_event calls runtime.abort()
    seen_start_kwargs: dict[str, Any] = {}
    prompt_started = threading.Event()
    abort_called = threading.Event()

    class _CancelableRuntime:
        is_alive = True

        def abort(self) -> None:
            abort_called.set()

        def prompt(self, _text: str, **_kwargs: Any) -> PiCycleResult:
            prompt_started.set()
            abort_called.wait(timeout=3.0)
            return PiCycleResult(
                status="error",
                output="",
                thinking=[],
                tool_calls=[],
                events=[],
                num_turns=0,
                duration_ms=10,
                input_tokens=None,
                output_tokens=None,
                cache_read_tokens=None,
                cache_write_tokens=None,
                cost_usd=None,
                provider=None,
                response_model=None,
                response_id=None,
                stop_reason=None,
                error="aborted",
            )

    def _start_with_thinking(
        *,
        workspace_dir: Path,
        session_dir: Path,
        model: str | None = None,
        thinking_level: str = "medium",
    ):
        seen_start_kwargs.update(
            workspace_dir=workspace_dir,
            session_dir=session_dir,
            model=model,
            thinking_level=thinking_level,
        )
        return _CancelableRuntime()

    monkeypatch.setattr("syke.runtime.start_pi_runtime", _start_with_thinking)
    monkeypatch.delenv("SYKE_ASK_THINKING_LEVEL", raising=False)

    mid_cancel = threading.Event()
    result_box: dict[str, Any] = {}

    def _run_ask() -> None:
        a, m = pi_ask_module.pi_ask(
            db,
            USER_ID,
            "slow query",
            cancel_event=mid_cancel,
            context_id="thread-99",
            sender_name="Browser",
        )
        result_box["answer"] = a
        result_box["meta"] = m

    t = threading.Thread(target=_run_ask, daemon=True)
    t.start()
    assert prompt_started.wait(timeout=3.0)
    mid_cancel.set()
    t.join(timeout=3.0)
    assert not t.is_alive()

    assert seen_start_kwargs["thinking_level"] == "high"
    assert pi_ask_module._resolve_ask_thinking_level("low") == "low"
    assert pi_ask_module._resolve_ask_thinking_level("max") == "max"
    assert abort_called.is_set()
    assert result_box["answer"] == "Canceled."
    assert result_box["meta"]["canceled"] is True
    assert result_box["meta"]["context_id"] == "thread-99"
    assert result_box["meta"]["sender_name"] == "Browser"
    db.close()


# ── 5. Security Regression Tests (Cancel, Outbox Ownership, SSRF, RO Socket) ──


def test_wait_for_remote_job_terminates_immediately_on_canceled(tmp_path: Path) -> None:
    """wait_for_remote_job returns immediately when status == 'canceled' (never hangs 120s)."""
    from syke.net.ask_remote import wait_for_remote_job

    outbox = NetOutboxDB(home=tmp_path)
    outbox.create_outbound_job(
        job_id="ask_canceled_1",
        target_pubkey="a" * 64,
        target_name="peer-b",
        question="Long search",
    )
    assert outbox.record_outbound_job_result(
        "ask_canceled_1",
        ok=False,
        error="Canceled",
        canceled=True,
        sender_pubkey="a" * 64,
    )

    t0 = time.monotonic()
    job = wait_for_remote_job(
        "ask_canceled_1",
        user_id=USER_ID,
        wait_s=30.0,
        home=tmp_path,
        allow_ipc_fallback=False,
    )
    elapsed = time.monotonic() - t0
    assert job["status"] == "canceled"
    assert elapsed < 2.0


def test_pending_cancels_multi_sender_isolation_cap_direction_and_req_id(
    tmp_path: Path, monkeypatch
) -> None:
    """_PENDING_CANCELS isolates senders, caps at 256, rejects outbound cancel, supports req_id."""
    import syke.net.sync as sync_mod

    (
        home_host,
        _home_client,
        _home_other,
        _dev_host,
        dev_client,
        dev_other,
        _cert_host,
        _cert_client,
        _cert_other,
    ) = _setup_paired_host_and_clients(tmp_path)

    owner = load_or_create_owner_identity(home=home_host)

    # 1. Flat req_id extraction works
    assert sync_mod._extract_cancel_task_id({"req_id": "flat-req-7"}) == "flat-req-7"
    assert (
        sync_mod._extract_cancel_task_id({"params": {"req_id": "nested-req-8"}}) == "nested-req-8"
    )

    # 2. Multi-sender isolation: unauthorized cancel MUST NOT clobber authorized pending cancel
    with sync_mod._ACTIVE_REMOTE_ASKS_LOCK:
        sync_mod._PENDING_CANCELS.clear()

    assert sync_mod.cancel_remote_ask_job(
        "pre-task-1",
        requester_pubkey=dev_client.pubkey_hex,
        owner_pubkey=owner.pubkey_hex,
        home=home_host,
    )
    assert sync_mod.cancel_remote_ask_job(
        "pre-task-1",
        requester_pubkey=dev_other.pubkey_hex,
        owner_pubkey=owner.pubkey_hex,
        home=home_host,
    )
    with sync_mod._ACTIVE_REMOTE_ASKS_LOCK:
        senders = sync_mod._PENDING_CANCELS.get("pre-task-1", {})
        assert dev_client.pubkey_hex.lower() in senders
        assert dev_other.pubkey_hex.lower() in senders

    # Executing the task sees authorized dev_client cancel and emits strictly ONE canceled result
    monkeypatch.setattr(
        "syke.net.sync._run_local_sidekick_ask",
        lambda **_kw: (_ for _ in ()).throw(AssertionError("Pre-canceled task must not run")),
    )
    pre_env = ValidatedEnvelope(
        sender_pubkey=dev_client.pubkey_hex,
        sender_name="Phone",
        envelope_id="env-pre-1",
        msg_type="task/request",
        wire_type="task/request",
        proto="syke.protocol.v2",
        sent_at=int(time.time()),
        ttl_s=600,
        hop_count=1,
        visited_pubkeys=(),
        payload=build_a2a_task_request(
            task_id="pre-task-1",
            question="Should be pre-canceled",
            sender_name="Phone",
            context_id="ctx-pre-1",
        ),
    )
    assert execute_remote_ask_job(pre_env, home=home_host) is True
    out_rows = NetOutboxDB(home=home_host).pending_outbox()
    canceled_results = []
    for row in out_rows:
        _s, raw = unwrap_gift_wrap(dev_client.keys, Event.from_json(row["event_json"]))
        if raw["type"] == "task/result":
            canceled_results.append(raw["payload"])
    assert len(canceled_results) == 1
    assert canceled_results[0]["state"] == "canceled"
    assert canceled_results[0]["context_id"] == "ctx-pre-1"

    # 3. task/cancel MUST refuse canceling an outbound job
    outbox = NetOutboxDB(home=home_host)
    outbox.create_outbound_job(
        job_id="outbound-job-1",
        target_pubkey=dev_other.pubkey_hex,
        target_name="other-box",
        question="My outbound question",
    )
    assert (
        sync_mod.cancel_remote_ask_job(
            "outbound-job-1",
            requester_pubkey=owner.pubkey_hex,
            owner_pubkey=owner.pubkey_hex,
            home=home_host,
        )
        is False
    )
    assert outbox.get_remote_job("outbound-job-1")["status"] == "queued"

    # 4. _PENDING_CANCELS cap at 256 evicts oldest entries
    with sync_mod._ACTIVE_REMOTE_ASKS_LOCK:
        sync_mod._PENDING_CANCELS.clear()
        base = time.monotonic()
        for idx in range(300):
            sync_mod._record_pending_cancel_locked(f"flood-{idx}", "a" * 64, base + idx * 0.001)
        total = sum(len(v) for v in sync_mod._PENDING_CANCELS.values())
        assert total == 256
        assert "flood-0" not in sync_mod._PENDING_CANCELS
        assert "flood-299" in sync_mod._PENDING_CANCELS
        sync_mod._PENDING_CANCELS.clear()


def test_outbound_job_enforces_target_pubkey_direction_and_terminal_state(tmp_path: Path) -> None:
    """Only the target peer can update/complete an outbound job, and never after terminal state."""
    outbox = NetOutboxDB(home=tmp_path)
    peer_a = "a" * 64
    peer_b = "b" * 64
    outbox.create_outbound_job(
        job_id="job-out-1",
        target_pubkey=peer_a,
        target_name="peer-a",
        question="Status?",
    )
    outbox.claim_remote_job(
        job_id="job-in-1",
        sender_pubkey=peer_a,
        sender_name="peer-a",
        question="Inbound?",
    )

    # Wrong peer cannot update or complete outbound job
    assert (
        outbox.record_outbound_job_update(
            "job-out-1", status="working", status_message="spoofed", sender_pubkey=peer_b
        )
        is None
    )
    assert (
        outbox.record_outbound_job_result(
            "job-out-1", ok=True, answer="spoofed", sender_pubkey=peer_b
        )
        is False
    )
    # Inbound job cannot be touched by outbound update/result helpers
    assert (
        outbox.record_outbound_job_result(
            "job-in-1", ok=True, answer="overwrite", sender_pubkey=peer_a
        )
        is False
    )

    # Authorized target peer succeeds once, then terminal state prevents later overwrite
    updated_job = outbox.record_outbound_job_update(
        "job-out-1", status="working", status_message="Thinking", sender_pubkey=peer_a
    )
    assert isinstance(updated_job, dict) and updated_job["status"] == "working"
    assert (
        outbox.record_outbound_job_result(
            "job-out-1", ok=True, answer="Real answer", sender_pubkey=peer_a
        )
        is True
    )
    assert (
        outbox.record_outbound_job_result(
            "job-out-1", ok=False, error="Late overwrite", sender_pubkey=peer_a
        )
        is False
    )
    final_job = outbox.get_remote_job("job-out-1")
    assert final_job is not None
    assert final_job["status"] == "completed"
    assert final_job["answer"] == "Real answer"


def test_resolve_blob_ref_validates_sha_and_blocks_ssrf(tmp_path: Path) -> None:
    """_resolve_blob_ref_if_present rejects bad sha256 and SSRF URLs unless matching configured relay."""
    import pytest

    from syke.net.keys import NetworkConfig, save_network_config
    from syke.net.sync import _resolve_blob_ref_if_present, _validate_blob_ref_relay_url
    from syke.pages.safe_reader import SafeReadError

    # 1. Invalid sha256 rejected before any network call
    for bad_sha in ("../etc/passwd", "short", "G" * 64, "a" * 63):
        with pytest.raises(ValueError, match="sha256"):
            _resolve_blob_ref_if_present(
                {
                    "_blob_ref": {
                        "sha256": bad_sha,
                        "relay_url": "https://relay.mysyke.com",
                        "key_b64url": "AAAA",
                    }
                },
                home=tmp_path,
            )

    # 2. SSRF URLs blocked when NOT configured as this machine's relay
    for bad_url in (
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1:8765",
        "https://127.0.0.1:8765",
        "https://192.168.1.10",
        "https://localhost:9000",
    ):
        with pytest.raises((SafeReadError, ValueError)):
            _resolve_blob_ref_if_present(
                {
                    "_blob_ref": {
                        "sha256": "a" * 64,
                        "relay_url": bad_url,
                        "key_b64url": "AAAA",
                    }
                },
                home=tmp_path,
            )

    # 3. Configured local relay URL is permitted when explicitly configured
    save_network_config(NetworkConfig(relay_url="http://127.0.0.1:18080"), home=tmp_path)
    assert (
        _validate_blob_ref_relay_url("http://127.0.0.1:18080", home=tmp_path)
        == "http://127.0.0.1:18080"
    )


def test_pi_ask_remote_readonly_uses_ro_socket_and_forwards_cancel_event(
    tmp_path: Path, monkeypatch
) -> None:
    """pi_ask(remote_readonly=True) passes ro_socket_path_for_user and forwards cancel_event."""
    from syke.daemon.ipc import ro_socket_path_for_user

    db, workspace, sessions = _open_workspace(tmp_path)
    monkeypatch.setattr(workspace_module, "WORKSPACE_ROOT", workspace)
    monkeypatch.setattr(workspace_module, "SESSIONS_DIR", sessions)
    monkeypatch.setattr(pi_ask_module, "get_selected_sources", lambda _uid: ())
    monkeypatch.setattr("syke.runtime.prompt_context.build_prompt", lambda *_a, **_kw: "prompt")

    captured: dict[str, Any] = {}

    class _FakeIsolatedRuntime:
        def __init__(self, **kwargs: Any) -> None:
            captured["init_kwargs"] = kwargs

        def start(self) -> None:
            captured["started"] = True

        def stop(self) -> None:
            captured["stopped"] = True

        def prompt(
            self,
            _text: str,
            *,
            timeout: float | None = None,
            on_event: Any = None,
            new_session: bool = False,
            session_name: str | None = None,
            cancel_event: threading.Event | None = None,
        ) -> PiCycleResult:
            del timeout, on_event, new_session, session_name
            captured["cancel_event"] = cancel_event
            return PiCycleResult(
                status="completed",
                output="Grounded answer",
                thinking=[],
                tool_calls=[],
                events=[],
                num_turns=1,
                duration_ms=5,
                input_tokens=1,
                output_tokens=1,
                cache_read_tokens=0,
                cache_write_tokens=0,
                cost_usd=0.0,
                provider="test",
                response_model="test-model",
                response_id="r1",
                stop_reason="end_turn",
                error=None,
            )

    import syke.llm.pi_client as pi_client_mod

    monkeypatch.setattr(pi_client_mod, "PiRuntime", _FakeIsolatedRuntime)

    cancel_ev = threading.Event()
    ans, meta = pi_ask_module.pi_ask(
        db,
        USER_ID,
        "remote question",
        remote_readonly=True,
        cancel_event=cancel_ev,
    )
    assert ans == "Grounded answer"
    assert meta["error"] is None
    assert captured["init_kwargs"]["daemon_socket_path"] == ro_socket_path_for_user(USER_ID)
    assert captured["cancel_event"] is cancel_ev
    assert captured["stopped"] is True
    db.close()
