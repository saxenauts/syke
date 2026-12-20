"""Tests for v2 self-learning loop reconnection: threads, wakes, timeline, and skill hot-reload."""

from __future__ import annotations

import ipaddress
import json
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from syke.control import write_receipt
from syke.daemon.web import query_ask, query_timeline
from syke.db import SykeDB
from syke.llm.pi_client import PiLaunchBinding
from syke.runtime import _normalize_runtime_key
from syke.runtime.pi_sessions import (
    list_sessions,
    list_syke_sessions_between,
    read_session,
)
from syke.runtime.pool import PiRuntimePool
from syke.runtime.self_view import _recent_runs_lines, build_live_telemetry

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_pi_session(
    sessions_dir: Path,
    *,
    filename: str,
    session_id: str,
    name: str | None,
    started_at: datetime,
    completed_at: datetime,
    num_turns: int = 1,
    tool_calls_count: int = 0,
    error: str | None = None,
    input_text: str = "Hello",
    output_text: str = "Done.",
    mtime: datetime | None = None,
) -> Path:
    sessions_dir.mkdir(parents=True, exist_ok=True)
    path = sessions_dir / filename
    entries: list[dict[str, object]] = [
        {
            "type": "session",
            "version": 3,
            "id": session_id,
            "timestamp": started_at.isoformat(),
            "cwd": str(sessions_dir.parent.parent / "workspace"),
        },
        {
            "type": "model_change",
            "id": f"model-{session_id}",
            "timestamp": started_at.isoformat(),
            "provider": "test-provider",
            "modelId": "test-model",
        },
    ]
    if name:
        entries.append(
            {
                "type": "session_info",
                "id": f"info-{session_id}",
                "timestamp": started_at.isoformat(),
                "name": name,
            }
        )
    entries.append(
        {
            "type": "message",
            "id": f"user-{session_id}",
            "timestamp": started_at.isoformat(),
            "message": {
                "role": "user",
                "content": [{"type": "text", "text": input_text}],
            },
        }
    )

    total_span_s = max(0.0, (completed_at - started_at).total_seconds())
    for turn_idx in range(max(1, num_turns)):
        is_last = turn_idx == max(1, num_turns) - 1
        frac = 1.0 if is_last else (turn_idx + 1) / max(1, num_turns)
        ts = started_at + timedelta(seconds=total_span_s * frac)
        content: list[dict[str, object]] = []
        if is_last and tool_calls_count > 0:
            for call_idx in range(tool_calls_count):
                content.append(
                    {
                        "type": "toolCall",
                        "id": f"call-{session_id}-{call_idx}",
                        "name": "bash",
                        "arguments": {"command": "echo ok"},
                    }
                )
        content.append({"type": "text", "text": output_text})
        entries.append(
            {
                "type": "message",
                "id": f"asst-{session_id}-{turn_idx}",
                "timestamp": ts.isoformat(),
                "message": {
                    "role": "assistant",
                    "provider": "test-provider",
                    "model": "test-model",
                    "content": content,
                    "usage": {
                        "input": 50,
                        "output": 10,
                        "cacheRead": 0,
                        "cacheWrite": 0,
                        "cost": {"total": 0.001},
                    },
                    "stopReason": "error" if (is_last and error) else "stop",
                    "errorMessage": error if is_last else None,
                },
            }
        )

    path.write_text(
        "".join(json.dumps(entry) + "\n" for entry in entries),
        encoding="utf-8",
    )
    if mtime is not None:
        ts_val = mtime.timestamp()
        os.utime(path, (ts_val, ts_val))
    return path


def test_operation_identity_maps_threads_as_asks_and_workers_as_workers(tmp_path: Path) -> None:
    now = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
    cases = [
        ("syke:ask:ask-1", "ask", "ask-1", False),
        ("syke:thread:thread-42", "ask", "thread-42", True),
        ("syke:synthesis:wake-7", "synthesis", "wake-7", False),
        ("syke:worker:wrk-9", "worker", "wrk-9", False),
        (None, "session", "raw-id", False),
    ]
    for idx, (name, expected_kind, expected_op_id, expected_is_thread) in enumerate(cases):
        sid = "raw-id" if name is None else f"sess-{idx}"
        path = _write_pi_session(
            tmp_path,
            filename=f"2026-12-20T10-00-0{idx}-000Z_{sid}.jsonl",
            session_id=sid,
            name=name,
            started_at=now,
            completed_at=now + timedelta(seconds=2),
        )
        parsed = read_session(path)
        assert parsed["kind"] == expected_kind
        assert parsed["operation_id"] == expected_op_id
        assert parsed["is_thread"] is expected_is_thread

    asks = list_sessions(tmp_path, kind="ask")
    assert {s["operation_id"] for s in asks} == {"ask-1", "thread-42"}
    workers = list_sessions(tmp_path, kind="worker")
    assert [s["operation_id"] for s in workers] == ["wrk-9"]


def test_list_syke_sessions_between_catches_persistent_threads_updated_in_window(
    tmp_path: Path,
) -> None:
    window_start = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
    window_end = datetime(2026, 12, 20, 11, 0, tzinfo=UTC)

    # 1. Persistent thread started 2 days earlier, updated inside the window -> MUST be returned!
    old_start = datetime(2026, 12, 18, 8, 0, tzinfo=UTC)
    recent_turn = datetime(2026, 12, 20, 10, 30, tzinfo=UTC)
    _write_pi_session(
        tmp_path,
        filename="2026-12-18T08-00-00-000Z_persist-1.jsonl",
        session_id="persist-1",
        name="syke:thread:th-persist",
        started_at=old_start,
        completed_at=recent_turn,
        num_turns=4,
        mtime=recent_turn,
    )

    # 2. Stale thread started & ended before window (old mtime) -> excluded without opening.
    _write_pi_session(
        tmp_path,
        filename="2026-12-18T07-00-00-000Z_stale-1.jsonl",
        session_id="stale-1",
        name="syke:thread:th-stale-mtime",
        started_at=old_start - timedelta(hours=1),
        completed_at=old_start - timedelta(minutes=50),
        mtime=old_start - timedelta(minutes=50),
    )

    # 3. Stale thread touched later (new mtime) but last message predates window -> excluded.
    _write_pi_session(
        tmp_path,
        filename="2026-12-18T06-00-00-000Z_stale-2.jsonl",
        session_id="stale-2",
        name="syke:thread:th-stale-touched",
        started_at=old_start - timedelta(hours=2),
        completed_at=old_start - timedelta(hours=1, minutes=50),
        mtime=recent_turn,
    )

    # 4. Worker created inside window -> excluded (not ask/synthesis).
    _write_pi_session(
        tmp_path,
        filename="2026-12-20T10-15-00-000Z_worker-1.jsonl",
        session_id="worker-1",
        name="syke:worker:wrk-1",
        started_at=datetime(2026, 12, 20, 10, 15, tzinfo=UTC),
        completed_at=datetime(2026, 12, 20, 10, 16, tzinfo=UTC),
        mtime=datetime(2026, 12, 20, 10, 16, tzinfo=UTC),
    )

    found = list_syke_sessions_between(
        tmp_path,
        start_at=window_start,
        end_at=window_end,
    )
    assert [s["operation_id"] for s in found] == ["th-persist"]
    assert found[0]["kind"] == "ask"
    assert found[0]["is_thread"] is True


def test_recent_runs_lines_and_live_telemetry_surface_up_to_5_threads_with_metrics(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    control = tmp_path / "control"
    sessions = control / "sessions"
    runtime_root = control / "runtime"
    workspace.mkdir(parents=True)
    sessions.mkdir(parents=True)
    db = SykeDB(workspace / "syke.db", user_id="person1")
    try:
        wake_done = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
        write_receipt(
            control,
            {
                "id": "wake-last",
                "started_at": (wake_done - timedelta(minutes=2)).isoformat(),
                "completed_at": wake_done.isoformat(),
                "status": "completed",
                "session_id": "sess-wake-last",
                "acknowledged_record_ids": [],
                "memex_updated": False,
            },
        )

        # Thread before last wake -> must NOT show up.
        _write_pi_session(
            sessions,
            filename="2026-12-20T09-30-00-000Z_pre-wake.jsonl",
            session_id="pre-wake",
            name="syke:thread:th-before-wake",
            started_at=wake_done - timedelta(minutes=30),
            completed_at=wake_done - timedelta(minutes=29),
            mtime=wake_done - timedelta(minutes=29),
        )

        # 6 live threads after last wake (including 1 slow 51s/14-turn/8-tool-call & 1 failed).
        specs = [
            ("th-1", 5, 4, 1, 0, None),
            ("th-2", 10, 12, 3, 2, None),
            ("th-3", 15, 20, 5, 4, None),
            ("th-4", 20, 30, 2, 1, "tool timed out"),
            ("th-5", 25, 8, 2, 1, None),
            ("th-6-slow", 30, 51, 14, 8, None),
        ]
        for op_id, mins_after, dur_s, turns, calls, err in specs:
            end_t = wake_done + timedelta(minutes=mins_after)
            start_t = end_t - timedelta(seconds=dur_s)
            _write_pi_session(
                sessions,
                filename=f"{start_t.strftime('%Y-%m-%dT%H-%M-%S-000Z')}_{op_id}.jsonl",
                session_id=op_id,
                name=f"syke:thread:{op_id}",
                started_at=start_t,
                completed_at=end_t,
                num_turns=turns,
                tool_calls_count=calls,
                error=err,
                mtime=end_t,
            )

        lines, failed_latest = _recent_runs_lines(
            control_dir=control,
            sessions_path=sessions,
            runtime_root=runtime_root,
        )
        assert failed_latest is None
        ask_lines = [line for line in lines if " ask " in line]
        assert len(ask_lines) == 5
        assert ask_lines[0].startswith("- Latest ask th-6-slow at ")
        assert "completed (51 s, 14 turns, 8 tool calls)" in ask_lines[0]
        assert "Session: " in ask_lines[0]

        joined = "\n".join(ask_lines)
        assert "th-5" in joined
        assert "th-4" in joined
        assert "failed: tool timed out (30 s, 2 turns, 1 tool call)" in joined
        assert "th-3" in joined
        assert "th-2" in joined
        # 6th oldest & pre-wake thread are excluded.
        assert "th-1" not in joined
        assert "th-before-wake" not in joined

        telemetry = build_live_telemetry(
            db,
            "person1",
            workspace_root=workspace,
            session_dir=sessions,
        )
        assert "- Latest ask th-6-slow at " in telemetry
        assert "(51 s, 14 turns, 8 tool calls)" in telemetry
    finally:
        db.close()


def test_web_query_ask_and_timeline_resolve_live_thread_sessions(tmp_path: Path) -> None:
    from syke.runtime import workspace as ws_mod

    sessions = ws_mod.CONTROL_ROOT / "sessions"
    now = datetime.now(UTC).replace(microsecond=0)
    old_start = now - timedelta(days=3)
    recent_turn = now - timedelta(minutes=5)

    _write_pi_session(
        sessions,
        filename=f"{old_start.strftime('%Y-%m-%dT%H-%M-%S-000Z')}_live-thread-sess.jsonl",
        session_id="live-thread-sess",
        name="syke:thread:thread-abc",
        started_at=old_start,
        completed_at=recent_turn,
        num_turns=3,
        tool_calls_count=2,
        input_text="Initial thread question",
        output_text="Follow-up thread answer",
        mtime=recent_turn,
    )
    _write_pi_session(
        sessions,
        filename=f"{recent_turn.strftime('%Y-%m-%dT%H-%M-%S-000Z')}_worker-sess.jsonl",
        session_id="worker-sess",
        name="syke:worker:worker-xyz",
        started_at=recent_turn,
        completed_at=recent_turn + timedelta(seconds=5),
        mtime=recent_turn + timedelta(seconds=5),
    )

    timeline = query_timeline("test_user", (now + timedelta(minutes=1)).isoformat(), days=1)
    ask_events = [ev for ev in timeline["events"] if ev["kind"] == "ask"]
    assert any(ev["id"] == "thread-abc" for ev in ask_events)

    detail = query_ask("test_user", "thread-abc")
    assert detail is not None
    assert detail["kind"] == "ask"
    assert detail["ask"]["id"] == "thread-abc"
    assert detail["ask"]["output_text"] == "Follow-up thread answer"
    assert detail["ask"]["num_turns"] == 3
    assert detail["transcript"]

    summary = query_ask("test_user", "thread-abc", summary=True)
    assert summary is not None
    assert summary["ask"]["id"] == "thread-abc"
    assert summary["ask"]["output_text"] == ""
    assert summary["transcript"] == []

    # Worker sessions are NOT returned by query_ask.
    assert query_ask("test_user", "worker-xyz") is None


def test_skills_fingerprint_triggers_singleton_key_and_proactive_pool_recycling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "syke.llm.pi_client.resolve_pi_launch_binding",
        lambda _model: PiLaunchBinding(provider="test", model="model"),
    )
    monkeypatch.setattr(
        "syke.runtime.pool.resolve_pi_launch_binding",
        lambda _model: PiLaunchBinding(provider="test", model="model"),
    )
    monkeypatch.setattr("syke.runtime.sandbox.sandbox_available", lambda: True)
    monkeypatch.delenv("SYKE_DISABLE_SANDBOX", raising=False)

    workspace = tmp_path / "workspace"
    sessions = tmp_path / "control" / "sessions"
    workspace.mkdir(parents=True)
    sessions.mkdir(parents=True)

    # 1. Singleton runtime key reflects skill additions & edits.
    key_empty = _normalize_runtime_key(workspace, sessions, None)
    skill_file = workspace / "skills" / "quick-scan" / "SKILL.md"
    skill_file.parent.mkdir(parents=True)
    skill_file.write_text("---\nname: quick-scan\ndescription: v1\n---\n", encoding="utf-8")
    key_v1 = _normalize_runtime_key(workspace, sessions, None)
    assert key_v1 != key_empty

    skill_file.write_text(
        "---\nname: quick-scan\ndescription: v2 updated skill\n---\n", encoding="utf-8"
    )
    key_v2 = _normalize_runtime_key(workspace, sessions, None)
    assert key_v2 != key_v1

    # 2. Warm pool proactively evicts & stops stale idle slot even when len(slots) < max_size!
    spawned_instances: list[_StubRuntime] = []

    class _StubRuntime:
        def __init__(self, **_kwargs: object) -> None:
            self.is_alive = False
            self.stopped_count = 0
            spawned_instances.append(self)

        def start(self, **_kwargs: object) -> None:
            self.is_alive = True

        def stop(self) -> None:
            self.is_alive = False
            self.stopped_count += 1

    monkeypatch.setattr("syke.runtime.pool.PiRuntime", _StubRuntime)

    pool = PiRuntimePool(name="foreground", max_size=2, min_warm=1, workspace_ro=True)
    try:
        # First turn warms slot 1.
        with pool.acquire(workspace_dir=workspace, session_dir=sessions) as lease1:
            rt1 = lease1.runtime
        assert len(spawned_instances) == 1
        assert rt1.is_alive is True
        assert rt1.stopped_count == 0

        # Second turn with unchanged skills reuses slot 1.
        with pool.acquire(workspace_dir=workspace, session_dir=sessions) as lease2:
            assert lease2.runtime is rt1
        assert len(spawned_instances) == 1

        # Syke creates a new self-learned skill during a wake -> next acquire MUST recycle slot 1
        # immediately even though max_size=2 and len(slots)=1!
        new_skill = workspace / "skills" / "peer-cache" / "SKILL.md"
        new_skill.parent.mkdir(parents=True)
        new_skill.write_text("---\nname: peer-cache\ndescription: fast\n---\n", encoding="utf-8")

        with pool.acquire(workspace_dir=workspace, session_dir=sessions) as lease3:
            rt2 = lease3.runtime
            assert rt2 is not rt1
            assert rt1.stopped_count == 1
            assert rt1.is_alive is False
            assert len(pool._slots) == 1
        assert len(spawned_instances) == 2
        assert rt2.is_alive is True
    finally:
        pool.stop_all()


_PERSONAL_PATTERNS = (
    re.compile(r"/(?:users|home)/[a-z][a-z0-9._-]*/"),
    re.compile(r"[a-z0-9._%+-]+@gmail\.com"),
    re.compile(r"[a-z0-9-]+\.vps\.[a-z0-9.-]+"),
)
_IPV4 = re.compile(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?!\.?\d)")


def _is_public_ipv4(candidate: str) -> bool:
    try:
        return ipaddress.ip_address(candidate).is_global
    except ValueError:
        return False


def _personal_identifier_hits(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8").lower()
    hits = [m.group(0) for pattern in _PERSONAL_PATTERNS for m in pattern.finditer(text)]
    hits += [m.group(0) for m in _IPV4.finditer(text) if _is_public_ipv4(m.group(0))]
    terms = [t.strip().lower() for t in os.environ.get("SYKE_FORBIDDEN_TERMS", "").split(",")]
    hits += [
        term
        for term in terms
        if term and re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", text)
    ]
    return hits


def test_self_learning_loop_test_has_no_personal_identifiers() -> None:
    path = Path(__file__).resolve()
    assert _personal_identifier_hits(path) == [], path
