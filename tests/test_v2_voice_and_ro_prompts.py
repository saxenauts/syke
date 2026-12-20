"""Tests for v2 truthful substrate prompts, machine identity, and workspace_ro CLI asks."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import time
from pathlib import Path
from typing import Any

import pytest

from syke.control import admit_record
from syke.db import SykeDB
from syke.llm.backends import pi_ask as pi_ask_module
from syke.llm.pi_client import PiCycleResult
from syke.memory.memex import update_memex
from syke.net.devices import (
    ensure_owner_host_initialized,
    load_devices_state,
    register_paired_peer,
    save_devices_state,
    sign_device_cert,
)
from syke.net.keys import load_or_create_owner_identity
from syke.net.peer_state import PeerStateDB
from syke.runtime import workspace as workspace_module
from syke.runtime.pool import SykeRuntimePools
from syke.runtime.prompt_context import (
    _resolve_machine_name,
    build_foreground_turn_bundle,
    build_prompt,
)

NOW = "2026-12-19 10:30 UTC (UTC+0)"
NOW_NEXT = "2026-12-19 10:31 UTC (UTC+0)"
REPO_ROOT = Path(__file__).resolve().parents[1]


def _open_workspace(tmp_path: Path, user_id: str = "person42") -> tuple[SykeDB, Path, Path]:
    workspace = tmp_path / "workspace"
    sessions = tmp_path / "control" / "sessions"
    workspace.mkdir(parents=True, exist_ok=True)
    sessions.mkdir(parents=True, exist_ok=True)
    return SykeDB(workspace / "syke.db", user_id=user_id), workspace, sessions


def _write_devices_name(home: Path, machine_name: str) -> None:
    net_dir = home / ".syke" / "network"
    net_dir.mkdir(parents=True, exist_ok=True)
    (net_dir / "devices.json").write_text(
        json.dumps({"this_device": {"name": machine_name}}),
        encoding="utf-8",
    )


def test_resolve_machine_name_prefers_devices_json_falls_back_to_hostname_never_unix_user(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("USER", "unixlogin42")
    monkeypatch.setenv("LOGNAME", "unixlogin42")

    # 1. Explicit devices.json this_device.name wins.
    home_named = tmp_path / "named"
    _write_devices_name(home_named, "  studio-box \n")
    assert _resolve_machine_name(home_named) == "studio-box"

    # 2. Missing devices.json falls back cleanly to hostname (domain stripped), strictly read-only.
    home_empty = tmp_path / "empty"
    home_empty.mkdir()
    monkeypatch.setattr("syke.runtime.prompt_context.socket.gethostname", lambda: "dev-node.local")
    assert _resolve_machine_name(home_empty) == "dev-node"
    assert list(home_empty.rglob("*")) == []

    # 3. Corrupt devices.json fails open to hostname.
    home_corrupt = tmp_path / "corrupt"
    net_dir = home_corrupt / ".syke" / "network"
    net_dir.mkdir(parents=True)
    (net_dir / "devices.json").write_text("{not valid json", encoding="utf-8")
    monkeypatch.setattr(
        "syke.runtime.prompt_context.socket.gethostname", lambda: "alpha-workstation.lan"
    )
    assert _resolve_machine_name(home_corrupt) == "alpha-workstation"

    # 4. Hostname failure never falls back to Unix login username.
    def _boom() -> str:
        raise OSError("hostname unavailable")

    monkeypatch.setattr("syke.runtime.prompt_context.socket.gethostname", _boom)
    fallback = _resolve_machine_name(home_empty)
    assert fallback == "this-machine"
    assert fallback != "unixlogin42"


def test_syke_self_truthful_in_v2_and_role_neutral() -> None:
    syke_self = (REPO_ROOT / "syke" / "runtime" / "syke_self.md").read_text(encoding="utf-8")
    assert "Nothing is pushed to the person yet." not in syke_self
    assert "quietly in the background during wakes" in syke_self
    assert "directly in live conversation across the person's devices" in syke_self
    assert "Changing things outside your memory and workspace" in syke_self
    assert "waits for the person" in syke_self


def test_foreground_turn_bundle_truthful_substrate_operating_notes_and_honest_hops(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("USER", "unixlogin42")
    db, workspace, sessions = _open_workspace(tmp_path, user_id="person42")
    try:
        update_memex(db, "person42", "## Active\n- Self-learning harness verification")
        (workspace / "OPERATING.md").write_text(
            "Check workspace/skills/fast_query.py before running full scans.\n",
            encoding="utf-8",
        )
        admit_record(
            sessions.parent,
            "Release checklist reviewed",
            received_at_override="2026-12-19T10:25:00+00:00",
        )

        home = tmp_path / "home"
        ensure_owner_host_initialized(home=home)
        owner = load_or_create_owner_identity(home=home)
        state = load_devices_state(home=home)
        state["this_device"]["name"] = "studio-box"
        save_devices_state(state, home=home)

        peer_pk = "3" * 64
        register_paired_peer(
            peer_pubkey=peer_pk,
            peer_name="render-node",
            peer_os="Linux",
            cert_json=sign_device_cert(
                owner, device_pubkey_hex=peer_pk, device_name="render-node", device_os="Linux"
            ),
            home=home,
        )
        PeerStateDB(home=home).upsert_peer_card(
            peer_pubkey=peer_pk,
            peer_name="render-node",
            os_name="Linux",
            capabilities={"remote_ask": True},
            last_seen_at=int(time.time()) - 7200,
        )

        local_bundle = build_foreground_turn_bundle(
            workspace,
            db=db,
            user_id="person42",
            question="Where is the release checklist?",
            now=NOW,
            home=home,
            session_dir=sessions,
            remote_readonly=False,
            hop_count=0,
            sender_name="Desktop",
        )
        custom_prompt = str(local_bundle["custom_prompt"])
        sections = local_bundle["sections"]
        assert isinstance(sections, dict)
        syke_memory = str(sections["syke_memory"])
        user_message = str(local_bundle["user_message"])

        # Band 0: static syke_self.md
        assert "Nothing is pushed to the person yet." not in custom_prompt

        # Band 1 ordering: static contract -> Live Chat -> Operating notes -> MEMEX
        assert (
            syke_memory.index("# Self-observation")
            < syke_memory.index("## Live Chat")
            < syke_memory.index("# Operating notes")
            < syke_memory.index("## MEMEX")
        )

        # Static contract truthfulness (real schema, workspace skills, No access:, network open)
        assert "Workspace read-only mode:" in syke_memory
        assert "Outbound network is open." in syke_memory
        assert "- No access:" in syke_memory
        assert f"- Workspace skills: {workspace.resolve() / 'skills'}" in syke_memory
        assert "source_id TEXT, target_id TEXT" in syke_memory
        assert "links(from_id, to_id, reason)" not in syke_memory

        # Live chat factual substrate + OPERATING.md + MEMEX
        assert "this machine is `studio-box`" in syke_memory
        assert "`syke_remember`" in syke_memory
        assert "`spawn_worker`" in syke_memory
        assert 'spawn_worker(on_peer="<peer>")' in syke_memory
        assert "`untrusted: true`" in syke_memory
        assert "- Paired peers: render-node." in syke_memory
        assert "fast_query.py" in syke_memory
        assert "Self-learning harness verification" in syke_memory

        # Band 2: turn_meta + pending record + "Someone is waiting." + question
        assert 'machine="studio-box"' in user_message
        assert 'device="Desktop"' in user_message
        assert 'peers="render-node:asleep"' in user_message
        assert "Release checklist reviewed" in user_message
        assert "Someone is waiting." in user_message
        assert user_message.endswith("Where is the release checklist?")

        # Band 1 stays byte-for-byte cache-stable across turns even when peer wakes up
        PeerStateDB(home=home).upsert_peer_card(
            peer_pubkey=peer_pk,
            peer_name="render-node",
            os_name="Linux",
            capabilities={"remote_ask": True},
            last_seen_at=int(time.time()) - 30,
        )
        next_bundle = build_foreground_turn_bundle(
            workspace,
            db=db,
            user_id="person42",
            question="Follow-up question",
            now=NOW_NEXT,
            home=home,
            session_dir=sessions,
            remote_readonly=False,
            hop_count=0,
            sender_name="Desktop",
        )
        assert next_bundle["sections"] == local_bundle["sections"]
        assert 'peers="render-node:awake"' in str(next_bundle["user_message"])

        # Zero hardcoded behavioral/persona scripts or false disclaimers
        for forbidden in (
            "## Voice & Live Conversation",
            "chief-of-staff",
            "Match the energy and length",
            "what's up?",
            "When device is a phone",
            "boilerplate uncertainty",
            "are not preloaded in remote chat",
            "links(from_id, to_id, reason)",
            "unixlogin42",
        ):
            assert forbidden not in syke_memory
            assert forbidden not in user_message

        # Remote read-only variant: honest offline localhost truth, OPERATING.md included, no syke_remember
        remote_bundle = build_foreground_turn_bundle(
            workspace,
            db=db,
            user_id="person42",
            question="Status check",
            now=NOW,
            home=home,
            session_dir=sessions,
            remote_readonly=True,
            hop_count=1,
            sender_name="Phone",
        )
        remote_sections = remote_bundle["sections"]
        assert isinstance(remote_sections, dict)
        remote_memory = str(remote_sections["syke_memory"])
        remote_user_msg = str(remote_bundle["user_message"])
        assert "this machine is `studio-box`" in remote_memory
        assert 'machine="studio-box"' in remote_user_msg
        assert "Outbound network is disabled" in remote_memory
        assert "localhost TCP/HTTP (127.0.0.1) are blocked" in remote_memory
        assert "Outbound network is open." not in remote_memory
        assert "are not preloaded in remote chat" not in remote_memory
        assert "# Operating notes" in remote_memory
        assert "fast_query.py" in remote_memory
        assert "Remote paired-device session" in remote_memory
        assert "`syke_remember` unavailable" in remote_memory
        assert 'spawn_worker(on_peer="<peer>")' in remote_memory
        assert "- Paired peers: render-node." in remote_memory

        # Hop >= 2: NEVER advertises on_peer delegation, explicitly states hop limit reached
        hop2_bundle = build_foreground_turn_bundle(
            workspace,
            db=db,
            user_id="person42",
            question="Second hop check",
            now=NOW,
            home=home,
            session_dir=sessions,
            remote_readonly=True,
            hop_count=2,
            sender_name="render-node",
        )
        hop2_sections = hop2_bundle["sections"]
        assert isinstance(hop2_sections, dict)
        hop2_memory = str(hop2_sections["syke_memory"])
        hop2_user_msg = str(hop2_bundle["user_message"])
        assert "on_peer" not in hop2_memory
        assert "on_peer" not in hop2_user_msg
        assert "hop limit reached" in hop2_memory
        assert "mesh/peers/" in hop2_memory
    finally:
        db.close()


def test_build_prompt_ask_workspace_ro_remote_ro_and_operating_notes_in_every_run(
    tmp_path: Path,
) -> None:
    db, workspace, sessions = _open_workspace(tmp_path, user_id="person99")
    try:
        update_memex(db, "person99", "## Projects\n- Clean CLI ask prompt")
        (workspace / "OPERATING.md").write_text(
            "SELF_LEARNED_OPERATING_NOTE\nReuse workspace/skills/index_lookup.py.\n",
            encoding="utf-8",
        )
        home = tmp_path / "home"
        _write_devices_name(home, "build-host")

        # 1. Local workspace_ro=True ask (CLI syke ask via foreground pool)
        ro_ask = build_prompt(
            workspace,
            db=db,
            user_id="person99",
            now=NOW,
            home=home,
            context="ask",
            session_dir=sessions,
            operation_id="ask-cli-1",
            answer_obligation="What's moving today?",
            time_limit_s=120,
            remote_readonly=False,
            workspace_ro=True,
            include_live_telemetry=False,
        )

        assert "# Self-observation" in ro_ask
        assert "# MEMEX" in ro_ask
        assert "Clean CLI ask prompt" in ro_ask
        assert "# Operating notes" in ro_ask
        assert "SELF_LEARNED_OPERATING_NOTE" in ro_ask
        assert "# This run" in ro_ask
        assert "this machine is `build-host`" in ro_ask
        assert "Workspace read-only mode:" in ro_ask
        assert "Workspace and `syke.db` are read-only during asks" in ro_ask
        assert "`syke_remember`" in ro_ask
        assert "Outbound network is open." in ro_ask
        assert "source_id TEXT, target_id TEXT" in ro_ask
        assert (
            "Someone is waiting. Answer from what you already know first, and look further "
            "into sources only when the question needs it."
        ) in ro_ask

        # Zero write/remote contradictions and zero persona scripts
        for forbidden in (
            "chief-of-staff",
            "When device is a phone",
            "What you write during an ask stays",
            "- Writable:",
            "your workspace: work here",
            "syke.db and its -wal and -shm files can be written",
            "Read and write it with sqlite3",
            "this is a remote chat session",
            "Outbound network is disabled",
            "are not preloaded in remote chat",
        ):
            assert forbidden not in ro_ask

        # 2. Remote read-only ask: shows OPERATING.md + truthful offline localhost network
        remote_ask = build_prompt(
            workspace,
            db=db,
            user_id="person99",
            now=NOW,
            home=home,
            context="ask",
            session_dir=sessions,
            operation_id="ask-remote-1",
            answer_obligation="Status?",
            remote_readonly=True,
            hop_count=1,
            sender_name="Phone",
        )
        assert "# Operating notes" in remote_ask
        assert "SELF_LEARNED_OPERATING_NOTE" in remote_ask
        assert "Outbound network is disabled" in remote_ask
        assert "localhost TCP/HTTP (127.0.0.1) are blocked" in remote_ask
        assert "are not preloaded in remote chat" not in remote_ask
        assert "chief-of-staff" not in remote_ask

        # 3. Default workspace_ro=False keeps legacy standalone ask behavior intact
        legacy_ask = build_prompt(
            workspace,
            db=db,
            user_id="person99",
            now=NOW,
            home=home,
            context="ask",
            session_dir=sessions,
            operation_id="ask-legacy-1",
            answer_obligation="Status?",
        )
        assert "# Operating notes" in legacy_ask
        assert "SELF_LEARNED_OPERATING_NOTE" in legacy_ask
        assert (
            "What you write during an ask stays; nothing is checked or rolled back." in legacy_ask
        )
        assert "this machine is `build-host`" in legacy_ask

        # 4. Synthesis wakes keep OPERATING.md and writable workspace
        wake_prompt = build_prompt(
            workspace,
            db=db,
            user_id="person99",
            now=NOW,
            home=home,
            context="synthesis",
            session_dir=sessions,
            operation_id="wake-1",
        )
        assert "# Operating notes" in wake_prompt
        assert "SELF_LEARNED_OPERATING_NOTE" in wake_prompt
    finally:
        db.close()


def test_pi_ask_passes_workspace_ro_for_pooled_cli_asks_and_remote_ro(
    db: SykeDB,
    user_id: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # Verify foreground and remote_ro pools really enforce workspace_ro=True.
    real_pools = SykeRuntimePools()
    assert real_pools.foreground.workspace_ro is True
    assert real_pools.remote_ro.workspace_ro is True

    workspace_root = tmp_path / "workspace"
    session_dir = tmp_path / "control" / "sessions"
    workspace_root.mkdir()
    session_dir.mkdir(parents=True)

    cycle = PiCycleResult(
        status="completed",
        output="ok",
        thinking=[],
        tool_calls=[],
        events=[],
        num_turns=1,
        duration_ms=5,
        input_tokens=10,
        output_tokens=2,
        cache_read_tokens=0,
        cache_write_tokens=0,
        cost_usd=0.0,
        provider="test",
        response_model="test-model",
        response_id="resp-1",
        stop_reason="stop",
        session_id="sess-1",
        session_file=str(session_dir / "sess-1.jsonl"),
        session_name="syke:ask:1",
        error=None,
    )

    class _FakeRuntime:
        is_alive = True

        def prompt(self, *_args: object, **_kwargs: object) -> PiCycleResult:
            return cycle

        def start(self, *_args: object, **_kwargs: object) -> None:
            return None

        def stop(self) -> None:
            return None

    class _FakeLease:
        def __init__(self) -> None:
            self.runtime = _FakeRuntime()

        def set_affinity(self, _key: str | None) -> None:
            return None

        def release(self, *, discard: bool = False) -> None:
            del discard

    class _FakePool:
        def acquire(self, **_kwargs: object) -> _FakeLease:
            return _FakeLease()

    class _FakePools:
        foreground = _FakePool()
        remote_ro = _FakePool()

    captured_calls: list[dict[str, Any]] = []

    def _capture_build_prompt(
        _ws: Path,
        *,
        workspace_ro: bool = False,
        remote_readonly: bool = False,
        **kwargs: Any,
    ) -> str:
        captured_calls.append(
            {
                "workspace_ro": workspace_ro,
                "remote_readonly": remote_readonly,
                **kwargs,
            }
        )
        return "prompt"

    monkeypatch.setattr(workspace_module, "WORKSPACE_ROOT", workspace_root)
    monkeypatch.setattr(workspace_module, "SESSIONS_DIR", session_dir)
    monkeypatch.setattr(pi_ask_module, "get_selected_sources", lambda _uid: ())
    monkeypatch.setattr("syke.runtime.prompt_context.build_prompt", _capture_build_prompt)
    monkeypatch.setattr("syke.runtime.pool.get_runtime_pools", lambda: _FakePools())
    monkeypatch.setattr("syke.daemon.ipc.get_active_scoped_registry", lambda _uid: None)
    monkeypatch.setattr("syke.runtime.start_pi_runtime", lambda **_kw: _FakeRuntime())
    monkeypatch.setattr("syke.llm.pi_client.PiRuntime", lambda **_kw: _FakeRuntime())

    # 1. Pooled CLI ask (interactive_thread=False, use_pool=True, remote_readonly=False) -> workspace_ro=True!
    ans1, _meta1 = pi_ask_module.pi_ask(
        db,
        user_id,
        "CLI pooled ask",
        interactive_thread=False,
        use_pool=True,
        remote_readonly=False,
    )
    assert ans1 == "ok"
    assert captured_calls[-1]["workspace_ro"] is True
    assert captured_calls[-1]["remote_readonly"] is False

    # 2. Legacy standalone non-pooled ask -> workspace_ro=False!
    ans2, _meta2 = pi_ask_module.pi_ask(
        db,
        user_id,
        "Legacy standalone ask",
        interactive_thread=False,
        use_pool=False,
        remote_readonly=False,
    )
    assert ans2 == "ok"
    assert captured_calls[-1]["workspace_ro"] is False
    assert captured_calls[-1]["remote_readonly"] is False

    # 3. Non-pooled remote_readonly ask -> workspace_ro=True!
    ans3, _meta3 = pi_ask_module.pi_ask(
        db,
        user_id,
        "Remote readonly ask",
        interactive_thread=False,
        use_pool=False,
        remote_readonly=True,
    )
    assert ans3 == "ok"
    assert captured_calls[-1]["workspace_ro"] is True
    assert captured_calls[-1]["remote_readonly"] is True


def test_pi_ask_interactive_thread_uses_honest_interactive_timeout(
    db: SykeDB,
    user_id: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    workspace_root = tmp_path / "workspace"
    session_dir = tmp_path / "control" / "sessions"
    workspace_root.mkdir()
    session_dir.mkdir(parents=True)

    cycle = PiCycleResult(
        status="completed",
        output="ok",
        thinking=[],
        tool_calls=[],
        events=[],
        num_turns=1,
        duration_ms=5,
        input_tokens=10,
        output_tokens=2,
        cache_read_tokens=0,
        cache_write_tokens=0,
        cost_usd=0.0,
        provider="test",
        response_model="test-model",
        response_id="resp-1",
        stop_reason="stop",
        session_id="sess-1",
        session_file=str(session_dir / "sess-1.jsonl"),
        session_name="syke:thread:1",
        error=None,
    )

    prompt_timeouts: list[float | None] = []
    bundle_limits: list[float | None] = []

    class _FakeRuntime:
        is_alive = True

        def prompt(self, *_args: object, **kwargs: Any) -> PiCycleResult:
            prompt_timeouts.append(kwargs.get("timeout"))
            return cycle

        def set_turn_context(self, *_args: object, **_kwargs: object) -> None:
            return None

        def start(self, *_args: object, **_kwargs: object) -> None:
            return None

        def stop(self) -> None:
            return None

    class _FakeLease:
        def __init__(self) -> None:
            self.runtime = _FakeRuntime()

        def set_affinity(self, _key: str | None) -> None:
            return None

        def release(self, *, discard: bool = False) -> None:
            del discard

    class _FakePool:
        def acquire(self, **_kwargs: object) -> _FakeLease:
            return _FakeLease()

    class _FakePools:
        foreground = _FakePool()
        remote_ro = _FakePool()

    def _capture_bundle(_ws: Path, **kwargs: Any) -> dict[str, Any]:
        bundle_limits.append(kwargs.get("time_limit_s"))
        return {
            "custom_prompt": "sys",
            "sections": {"syke_memory": "mem"},
            "user_message": "hi",
        }

    def _capture_prompt(_ws: Path, **kwargs: Any) -> str:
        bundle_limits.append(kwargs.get("time_limit_s"))
        return "prompt"

    monkeypatch.setattr(workspace_module, "WORKSPACE_ROOT", workspace_root)
    monkeypatch.setattr(workspace_module, "SESSIONS_DIR", session_dir)
    monkeypatch.setattr(pi_ask_module, "get_selected_sources", lambda _uid: ())
    monkeypatch.setattr(pi_ask_module, "ASK_TIMEOUT", 600)
    monkeypatch.setattr(pi_ask_module, "INTERACTIVE_ASK_TIMEOUT", 120)
    monkeypatch.setattr("syke.runtime.prompt_context.build_foreground_turn_bundle", _capture_bundle)
    monkeypatch.setattr("syke.runtime.prompt_context.build_prompt", _capture_prompt)
    monkeypatch.setattr("syke.runtime.pool.get_runtime_pools", lambda: _FakePools())
    monkeypatch.setattr("syke.daemon.ipc.get_active_scoped_registry", lambda _uid: None)
    monkeypatch.setattr("syke.runtime.start_pi_runtime", lambda **_kw: _FakeRuntime())
    monkeypatch.setattr("syke.llm.pi_client.PiRuntime", lambda **_kw: _FakeRuntime())

    # 1. Interactive chat thread defaults to INTERACTIVE_ASK_TIMEOUT (120s), not 600s
    pi_ask_module.pi_ask(
        db,
        user_id,
        "What changed today?",
        interactive_thread=True,
        use_pool=True,
    )
    assert bundle_limits[-1] == 120.0
    assert prompt_timeouts[-1] == 120.0

    # 2. Explicit timeout override still wins on interactive threads
    pi_ask_module.pi_ask(
        db,
        user_id,
        "Custom budget",
        interactive_thread=True,
        use_pool=True,
        timeout=75,
    )
    assert bundle_limits[-1] == 75.0
    assert prompt_timeouts[-1] == 75.0

    # 3. Non-interactive CLI ask keeps full ASK_TIMEOUT (600s)
    pi_ask_module.pi_ask(
        db,
        user_id,
        "Deep CLI ask",
        interactive_thread=False,
        use_pool=True,
    )
    assert bundle_limits[-1] == 600.0
    assert prompt_timeouts[-1] == 600.0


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


def test_voice_and_prompt_files_have_no_personal_identifiers() -> None:
    checked_files = (
        REPO_ROOT / "syke" / "runtime" / "syke_self.md",
        REPO_ROOT / "syke" / "runtime" / "prompt_context.py",
        REPO_ROOT / "syke" / "runtime" / "self_view.py",
        REPO_ROOT / "syke" / "runtime" / "pi_sessions.py",
        REPO_ROOT / "syke" / "runtime" / "__init__.py",
        REPO_ROOT / "syke" / "runtime" / "pool.py",
        REPO_ROOT / "syke" / "llm" / "backends" / "pi_ask.py",
        Path(__file__).resolve(),
    )
    for path in checked_files:
        assert _personal_identifier_hits(path) == [], path
