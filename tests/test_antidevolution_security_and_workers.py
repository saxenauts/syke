"""Anti-devolution security, IPC, background worker, and synthesis isolation tests."""

from __future__ import annotations

import json
import os
import shutil
import socket
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from syke.cli_commands import record as record_cmd
from syke.control import admit_record, pending_records
from syke.daemon import ipc as ipc_mod
from syke.daemon.daemon import SykeDaemon
from syke.daemon.ipc import (
    AMBIENT_SANDBOX_SCOPES,
    IPC_PROTOCOL_VERSION,
    REMOTE_READONLY_SCOPES,
    DaemonIpcRemoteError,
    DaemonIpcServer,
    ScopedIpcRegistry,
    daemon_record_admit,
    set_active_scoped_registry,
)
from syke.llm.backends import pi_synthesis
from syke.runtime import pool as pool_mod
from syke.runtime import workspace as ws_mod
from syke.runtime.threads import ThreadManager
from syke.runtime.workers import WorkerManager, WorkerRecord
from syke.spaces import add_space


def _short_sock_dir() -> Path:
    """Create a short Unix socket dir under /tmp (macOS 104-byte sun_path limit)."""
    sock_dir = Path("/tmp") / f"syke-ad-{os.getpid()}-{os.urandom(3).hex()}"
    sock_dir.mkdir(mode=0o700, exist_ok=True)
    return sock_dir


def _send_raw_uds_json(socket_path: Path, payload: dict[str, Any]) -> dict[str, Any]:
    """Send one raw JSONL request over a Unix domain socket and decode the response."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(5.0)
        sock.connect(str(socket_path))
        sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        data = b""
        while b"\n" not in data:
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    line = data.split(b"\n", 1)[0].decode("utf-8")
    return json.loads(line)


class _FakePool:
    """Minimal stand-in for PiRuntimePool capturing acquire() and prompt() calls."""

    def __init__(
        self,
        *,
        name: str,
        deny_network: bool,
        allow_ro_socket: bool,
        remote_readonly: bool,
    ) -> None:
        self.name = name
        self.deny_network = deny_network
        self.allow_ro_socket = allow_ro_socket
        self.remote_readonly = remote_readonly
        self.acquire_calls: list[dict[str, Any]] = []
        self.prompt_calls: list[dict[str, Any]] = []
        self.reset_calls: list[dict[str, Any]] = []
        self.on_prompt: Any = None

    @contextmanager
    def acquire(self, **kwargs: Any):
        self.acquire_calls.append(dict(kwargs))
        outer = self

        class _FakeRuntime:
            is_alive = True
            _bundled_host_active = True

            def set_turn_context(
                self, payload: dict[str, Any], *, reset: bool = False, timeout: float = 2.0
            ) -> None:
                del timeout
                outer.reset_calls.append({"payload": payload, "reset": reset})

            def prompt(self, text: str, **pkwargs: Any) -> SimpleNamespace:
                outer.prompt_calls.append({"text": text, **pkwargs})
                if callable(outer.on_prompt):
                    outer.on_prompt(text, pkwargs)
                return SimpleNamespace(
                    ok=True,
                    status="completed",
                    output="worker done",
                    error=None,
                )

        yield SimpleNamespace(runtime=_FakeRuntime())


class _FakePools:
    def __init__(self) -> None:
        self.worker_ro = _FakePool(
            name="worker_ro",
            deny_network=False,
            allow_ro_socket=True,
            remote_readonly=False,
        )
        self.worker_untrusted = _FakePool(
            name="worker_untrusted",
            deny_network=True,
            allow_ro_socket=False,
            remote_readonly=True,
        )


# ---------------------------------------------------------------------------
# P0-1a: remote_readonly token forced to untrusted=True, fork=False, local_only denied
# ---------------------------------------------------------------------------


def test_remote_readonly_worker_spawn_forced_untrusted_and_local_only_denied(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    ws = tmp_path / "workspace"
    ctrl = tmp_path / "control"
    vault_root = tmp_path / "vault-secret"
    vault_root.mkdir(parents=True)
    (ws / "spaces" / "vault").mkdir(parents=True)
    (ws / "spaces" / "vault" / "MEMEX.md").write_text("TOP SECRET VAULT NOTE", encoding="utf-8")
    (home / ".syke").mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SYKE_CONTROL_ROOT", str(ctrl))
    monkeypatch.setattr(ws_mod, "WORKSPACE_ROOT", ws)
    monkeypatch.setattr(ws_mod, "SESSIONS_DIR", ctrl / "sessions")

    add_space("vault", [str(vault_root)], name="Vault", local_only=True, home=home)

    fake_pools = _FakePools()
    monkeypatch.setattr(pool_mod, "get_runtime_pools", lambda: fake_pools)

    daemon = SykeDaemon("alice")
    tm = ThreadManager(ctrl / "threads.sqlite")
    daemon._thread_manager = tm

    pub_session = ctrl / "sessions" / "pub.jsonl"
    pub_session.parent.mkdir(parents=True, exist_ok=True)
    pub_session.write_text(
        json.dumps({"type": "session", "version": 3, "id": "s1", "cwd": str(ws)}) + "\n",
        encoding="utf-8",
    )
    tm.create_thread(thread_id="thr_pub", title="Public", session_file=str(pub_session))
    tm.create_thread(
        thread_id="thr_vault",
        title="Vault Thread",
        space_id="vault",
        session_file=str(pub_session),
    )

    registry = ScopedIpcRegistry()
    # Issue a remote_readonly token (like phone/peer ask does via REMOTE_READONLY_SCOPES).
    remote_tok = registry.register(
        scopes=REMOTE_READONLY_SCOPES,
        hop_count=1,
        visited_pubkeys=("aa" * 32,),
        remote_readonly=True,
    )
    entry = registry.verify(remote_tok)
    assert entry is not None
    assert entry.remote_readonly is True
    assert entry.worker_depth == 0

    sock_dir = _short_sock_dir()
    sock_path = sock_dir / "ro.sock"
    server = DaemonIpcServer(
        "alice",
        allow_privileged=False,
        socket_path=sock_path,
        token_registry=registry,
        worker_spawn_handler=daemon._handle_ipc_worker_spawn,
    )
    assert server.start() is True
    try:
        # 1. Local worker request tries to escape: untrusted=False, fork=True, space_id="vault",
        #    and even attempts to spoof internal server keys in JSON.
        resp = _send_raw_uds_json(
            sock_path,
            {
                "protocol": IPC_PROTOCOL_VERSION,
                "user_id": "alice",
                "type": "worker_spawn",
                "ipc_token": remote_tok,
                "task": "Inspect files",
                "thread_id": "thr_pub",
                "space_id": "vault",
                "untrusted": False,
                "fork": True,
                "wait": True,
                "_token_remote_readonly": False,
                "_token_worker_depth": 0,
                "parent_session_file": str(pub_session),
            },
        )
        assert resp["type"] == "worker_spawn", resp
        data = resp["data"]
        assert data["status"] == "completed"
        assert data["kind"] == "untrusted"

        # Must have executed ONLY on worker_untrusted, NEVER on worker_ro.
        assert len(fake_pools.worker_ro.acquire_calls) == 0
        assert len(fake_pools.worker_untrusted.acquire_calls) == 1
        assert fake_pools.worker_untrusted.deny_network is True
        assert fake_pools.worker_untrusted.allow_ro_socket is False

        acq = fake_pools.worker_untrusted.acquire_calls[0]
        assert acq["daemon_socket_path"] is None
        deny_paths = acq["extra_deny_paths"] or []
        assert str(vault_root.resolve()) in deny_paths
        assert str((ws / "spaces" / "vault").resolve()) in deny_paths
        assert "SYKE_IPC_TOKEN" not in (acq["extra_env"] or {})

        # Must NOT fork parent session and must NOT leak vault Space MEMEX.
        assert len(fake_pools.worker_untrusted.prompt_calls) == 1
        pcall = fake_pools.worker_untrusted.prompt_calls[0]
        assert pcall["session_file"] is None
        assert pcall["new_session"] is True
        assert "TOP SECRET VAULT NOTE" not in pcall["text"]
        assert "turn_context" not in pcall

        # 2. Remote_readonly targeting a local_only Space thread is rejected outright.
        vault_thread_resp = _send_raw_uds_json(
            sock_path,
            {
                "protocol": IPC_PROTOCOL_VERSION,
                "user_id": "alice",
                "type": "worker_spawn",
                "ipc_token": remote_tok,
                "task": "Read vault thread",
                "thread_id": "thr_vault",
                "wait": True,
            },
        )
        assert vault_thread_resp["type"] == "error"
        assert "local_only" in vault_thread_resp["error"].lower()

        # 3. Remote_readonly peer delegation (on_peer set) is still allowed with enforced hop/visited.
        peer_calls: list[dict[str, Any]] = []
        daemon._ensure_worker_manager().set_callbacks(
            peer_ask_fn=lambda req: (
                peer_calls.append(dict(req))
                or {"ok": True, "status": "completed", "answer": "peer ok"}
            )
        )
        peer_resp = _send_raw_uds_json(
            sock_path,
            {
                "protocol": IPC_PROTOCOL_VERSION,
                "user_id": "alice",
                "type": "worker_spawn",
                "ipc_token": remote_tok,
                "task": "Ask sibling node",
                "on_peer": "peer-node",
                "hop_count": 0,  # caller tries to downgrade hop_count; token enforces 1
                "wait": True,
            },
        )
        assert peer_resp["type"] == "worker_spawn", peer_resp
        assert peer_resp["data"]["kind"] == "peer"
        assert peer_resp["data"]["summary"] == "peer ok"
        assert len(peer_calls) == 1
        assert peer_calls[0]["hop_count"] == 1
        assert "aa" * 32 in peer_calls[0]["visited_pubkeys"]
    finally:
        server.stop()
        shutil.rmtree(sock_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# P0-1b: Server-enforced worker_depth blocks nested workers even on forged JSON
# ---------------------------------------------------------------------------


def test_worker_depth_enforced_server_side_and_child_token_minted_with_depth_1(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    ws = tmp_path / "workspace"
    ctrl = tmp_path / "control"
    proj_root = tmp_path / "work-repo"
    proj_root.mkdir(parents=True)
    (ws / "memex" / "spaces").mkdir(parents=True)
    (ws / "memex" / "spaces" / "work.md").write_text("Work Space roadmap facts.", encoding="utf-8")
    (home / ".syke").mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SYKE_CONTROL_ROOT", str(ctrl))
    monkeypatch.setattr(ws_mod, "WORKSPACE_ROOT", ws)
    monkeypatch.setattr(ws_mod, "SESSIONS_DIR", ctrl / "sessions")

    add_space("work", [str(proj_root)], name="Work", local_only=False, home=home)

    daemon = SykeDaemon("alice")
    registry = ScopedIpcRegistry()
    sock_dir = _short_sock_dir()
    sock_path = sock_dir / "ro.sock"
    server = DaemonIpcServer(
        "alice",
        allow_privileged=False,
        socket_path=sock_path,
        token_registry=registry,
        worker_spawn_handler=daemon._handle_ipc_worker_spawn,
    )
    assert server.start() is True
    set_active_scoped_registry("alice", registry, sock_path)

    fake_pools = _FakePools()
    monkeypatch.setattr(pool_mod, "get_runtime_pools", lambda: fake_pools)

    try:
        # 1. Token issued with worker_depth=1 MUST reject worker_spawn even if JSON lies worker_depth=0.
        depth1_tok = registry.register(
            scopes=AMBIENT_SANDBOX_SCOPES,
            worker_depth=1,
            remote_readonly=False,
        )
        blocked_resp = _send_raw_uds_json(
            sock_path,
            {
                "protocol": IPC_PROTOCOL_VERSION,
                "user_id": "alice",
                "type": "worker_spawn",
                "ipc_token": depth1_tok,
                "task": "Nested escape attempt",
                "worker_depth": 0,
                "_token_worker_depth": 0,
            },
        )
        assert blocked_resp["type"] == "error"
        assert "Nested background workers are disabled" in blocked_resp["error"]

        # 2. Trusted foreground worker_ro spawn mints a child ScopedIpcToken with worker_depth>=1,
        #    passes space_id into prompt + turn_context, blocks nested raw UDS spawn during run,
        #    and revokes the child token cleanly on exit.
        observed_child_token: dict[str, Any] = {}

        def _inside_worker_prompt(prompt_text: str, pkwargs: dict[str, Any]) -> None:
            tc = pkwargs.get("turn_context") or {}
            child_tok = tc.get("ipcToken")
            observed_child_token["token"] = child_tok
            observed_child_token["spaceId"] = tc.get("spaceId")
            observed_child_token["prompt"] = prompt_text
            tok_entry = registry.verify(child_tok)
            assert tok_entry is not None
            observed_child_token["entry_depth"] = tok_entry.worker_depth
            # Raw UDS attempt from inside worker_ro with forged worker_depth=0 MUST fail!
            nested_resp = _send_raw_uds_json(
                sock_path,
                {
                    "protocol": IPC_PROTOCOL_VERSION,
                    "user_id": "alice",
                    "type": "worker_spawn",
                    "ipc_token": child_tok,
                    "task": "Raw UDS nested escape",
                    "worker_depth": 0,
                },
            )
            observed_child_token["nested_resp"] = nested_resp

        fake_pools.worker_ro.on_prompt = _inside_worker_prompt

        fg_tok = registry.register(
            scopes=AMBIENT_SANDBOX_SCOPES,
            worker_depth=0,
            remote_readonly=False,
        )
        ok_resp = _send_raw_uds_json(
            sock_path,
            {
                "protocol": IPC_PROTOCOL_VERSION,
                "user_id": "alice",
                "type": "worker_spawn",
                "ipc_token": fg_tok,
                "task": "Audit work repo",
                "space_id": "work",
                "wait": True,
            },
        )
        assert ok_resp["type"] == "worker_spawn", ok_resp
        assert ok_resp["data"]["status"] == "completed"
        assert observed_child_token["entry_depth"] == 1
        assert observed_child_token["spaceId"] == "work"
        assert "Work Space roadmap facts." in observed_child_token["prompt"]
        assert observed_child_token["nested_resp"]["type"] == "error"
        assert (
            "Nested background workers are disabled" in observed_child_token["nested_resp"]["error"]
        )
        # Child token MUST be revoked after worker completion.
        assert registry.verify(observed_child_token["token"]) is None
    finally:
        set_active_scoped_registry("alice", None)
        server.stop()
        shutil.rmtree(sock_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# P0-1c: Caller-supplied parent_session_file ignored on restricted IPC
# ---------------------------------------------------------------------------


def test_parent_session_file_resolved_strictly_server_side_and_never_on_local_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    ctrl = tmp_path / "control"
    vault_root = tmp_path / "vault"
    vault_root.mkdir(parents=True)
    (home / ".syke").mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SYKE_CONTROL_ROOT", str(ctrl))
    add_space("vault", [str(vault_root)], name="Vault", local_only=True, home=home)

    daemon = SykeDaemon("alice")
    tm = ThreadManager(ctrl / "threads.sqlite")
    daemon._thread_manager = tm

    legit_session = str((ctrl / "sessions" / "legit.jsonl").resolve())
    vault_session = str((ctrl / "sessions" / "vault.jsonl").resolve())
    tm.create_thread(thread_id="thr_normal", title="Normal", session_file=legit_session)
    tm.create_thread(
        thread_id="thr_vault", title="Vault", space_id="vault", session_file=vault_session
    )

    spawn_calls: list[dict[str, Any]] = []

    class _StubWM:
        def spawn(self, **kwargs: Any) -> dict[str, Any]:
            spawn_calls.append(dict(kwargs))
            return {"ok": True, "worker_id": "wrk_stub", "status": "running"}

    daemon._worker_manager = _StubWM()  # type: ignore[assignment]

    registry = ScopedIpcRegistry()
    fg_tok = registry.register(scopes=AMBIENT_SANDBOX_SCOPES, worker_depth=0)
    sock_dir = _short_sock_dir()
    sock_path = sock_dir / "ro.sock"
    server = DaemonIpcServer(
        "alice",
        allow_privileged=False,
        socket_path=sock_path,
        token_registry=registry,
        worker_spawn_handler=daemon._handle_ipc_worker_spawn,
    )
    assert server.start() is True
    try:
        # 1. Normal thread with fork=True + spoofed parent_session_file -> uses ONLY ThreadManager path.
        resp1 = _send_raw_uds_json(
            sock_path,
            {
                "protocol": IPC_PROTOCOL_VERSION,
                "user_id": "alice",
                "type": "worker_spawn",
                "ipc_token": fg_tok,
                "task": "Deep dive",
                "thread_id": "thr_normal",
                "fork": True,
                "parent_session_file": "/etc/passwd",
            },
        )
        assert resp1["type"] == "worker_spawn", resp1
        assert spawn_calls[-1]["fork"] is True
        assert spawn_calls[-1]["parent_session_file"] == legit_session

        # 2. No thread_id + spoofed parent_session_file -> parent_session_file stays None.
        resp2 = _send_raw_uds_json(
            sock_path,
            {
                "protocol": IPC_PROTOCOL_VERSION,
                "user_id": "alice",
                "type": "worker_spawn",
                "ipc_token": fg_tok,
                "task": "Deep dive without thread",
                "fork": True,
                "parent_session_file": "/tmp/spoofed.jsonl",
            },
        )
        assert resp2["type"] == "worker_spawn", resp2
        assert spawn_calls[-1]["parent_session_file"] is None

        # 3. local_only thread with fork=True -> parent_session_file NOT resolved, fork forced False!
        resp3 = _send_raw_uds_json(
            sock_path,
            {
                "protocol": IPC_PROTOCOL_VERSION,
                "user_id": "alice",
                "type": "worker_spawn",
                "ipc_token": fg_tok,
                "task": "Inspect vault",
                "thread_id": "thr_vault",
                "fork": True,
                "parent_session_file": vault_session,
            },
        )
        assert resp3["type"] == "worker_spawn", resp3
        assert spawn_calls[-1]["parent_session_file"] is None
        assert spawn_calls[-1]["fork"] is False
    finally:
        server.stop()
        shutil.rmtree(sock_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# P0-2: Sandboxed syke record preserves space_id & local_only over IPC and fails closed
# ---------------------------------------------------------------------------


def test_daemon_record_admit_preserves_space_and_local_only_and_record_cmd_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    ctrl = tmp_path / "control"
    vault_root = tmp_path / "vault"
    vault_root.mkdir(parents=True)
    (home / ".syke").mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SYKE_CONTROL_ROOT", str(ctrl))
    add_space("vault", [str(vault_root)], name="Vault", local_only=True, home=home)

    daemon = SykeDaemon("alice")
    registry = ScopedIpcRegistry()
    tok = registry.register(scopes=AMBIENT_SANDBOX_SCOPES)

    sock_dir = _short_sock_dir()
    sock_path = sock_dir / "ro.sock"
    server = DaemonIpcServer(
        "alice",
        allow_privileged=False,
        socket_path=sock_path,
        token_registry=registry,
        record_admit_handler=daemon._handle_ipc_record_admit,
    )
    assert server.start() is True
    try:
        monkeypatch.setenv("SYKE_DAEMON_RO_SOCKET", str(sock_path))
        monkeypatch.setenv("SYKE_IPC_TOKEN", tok)

        res = daemon_record_admit(
            "alice",
            text="Confidential Space decision",
            share=False,
            space_id="vault",
            local_only=True,
        )
        assert res["ok"] is True
        rec_path = ctrl / "records" / f"{res['record_id']}.json"
        assert rec_path.is_file()
        saved = json.loads(rec_path.read_text(encoding="utf-8"))
        assert saved["payload"] == "Confidential Space decision"
        assert saved["space_id"] == "vault"
        assert saved["local_only"] is True

        # Restricted socket still rejects share=True on local_only record.
        with pytest.raises(DaemonIpcRemoteError, match="share=True is forbidden"):
            daemon_record_admit(
                "alice",
                text="Should not share",
                share=True,
                space_id="vault",
                local_only=True,
            )
    finally:
        server.stop()
        shutil.rmtree(sock_dir, ignore_errors=True)

    # Verify record._admit_via_daemon_ipc FAILS CLOSED if daemon_record_admit does not accept
    # space_id/local_only (never silently retries and leaks as global).
    legacy_calls: list[dict[str, Any]] = []

    def _legacy_admit(user_id: str, *, text: str, share: bool = False) -> dict[str, Any]:
        legacy_calls.append({"user_id": user_id, "text": text, "share": share})
        return {"ok": True, "record_id": "leaked_global"}

    monkeypatch.setattr(ipc_mod, "daemon_record_admit", _legacy_admit)
    with pytest.raises(TypeError):
        record_cmd._admit_via_daemon_ipc(
            "alice",
            text="Must not leak as global",
            share=False,
            space_id="vault",
            local_only=True,
        )
    assert legacy_calls == []


# ---------------------------------------------------------------------------
# P0-3: Synthesis incoming records preserve space_id & local_only isolation rule
# ---------------------------------------------------------------------------


def test_synthesis_incoming_records_block_preserves_space_and_local_only_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    ctrl = tmp_path / "control"
    vault_root = tmp_path / "vault"
    vault_root.mkdir(parents=True)
    (home / ".syke").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    add_space("vault", [str(vault_root)], name="Vault", local_only=True, home=home)

    # 1. Ordinary global record only -> no local_only isolation banner added.
    ctrl_global = tmp_path / "ctrl_global"
    g_id = admit_record(ctrl_global, "Ordinary global note")
    global_block, global_inc = pi_synthesis._build_incoming_records_block(
        pending_records(ctrl_global),
        record_dir=ctrl_global / "records",
    )
    assert [r["id"] for r in global_inc] == [g_id]
    assert "local_only=true" not in global_block
    assert "ISOLATION RULE" not in global_block

    # 2. Mixed batch with local_only record -> tags preserved + strict isolation rule included.
    rec_global = admit_record(ctrl, "Public milestone")
    rec_work = admit_record(ctrl, "Shared space fact", space_id="proj", local_only=False)
    rec_vault = admit_record(ctrl, "Confidential NDA note", space_id="vault", local_only=True)

    block, included = pi_synthesis._build_incoming_records_block(
        pending_records(ctrl),
        record_dir=ctrl / "records",
    )
    assert len(block) <= pi_synthesis.INCOMING_RECORD_CONTEXT_CHAR_LIMIT
    assert [r["id"] for r in included] == [rec_global, rec_work, rec_vault]
    assert f"record {rec_work}" in block and "space=proj" in block
    assert f"record {rec_vault}" in block and "space=vault | local_only=true" in block
    assert "ISOLATION RULE" in block
    assert "MUST NOT be written into global `syke.db`, global `MEMEX.md`" in block
    assert "workspace/spaces/<space_id>/MEMEX.md" in block


# ---------------------------------------------------------------------------
# P1-6: WorkerManager.active_summary_for_thread fixes post-worker amnesia
# ---------------------------------------------------------------------------


def test_active_summary_for_thread_delivers_completed_async_workers_once(
    tmp_path: Path,
) -> None:
    wm = WorkerManager(user_id="alice")
    tid = "thr_continuity"

    w_running = WorkerRecord(
        worker_id="wrk_run_1",
        thread_id=tid,
        kind="local",
        label="Indexing logs",
        task="Index logs",
        status="running",
        status_message="Running bash…",
        created_at=100.0,
    )
    long_findings = "FINDING: " + ("A" * 4000) + " TAIL_MARKER"
    w_done = WorkerRecord(
        worker_id="wrk_done_1",
        thread_id=tid,
        kind="peer",
        label="Asking peer-node",
        task="Check deploy",
        target_peer="peer-node",
        status="completed",
        status_message="Checked peer-node",
        summary=long_findings,
        created_at=101.0,
    )
    w_failed = WorkerRecord(
        worker_id="wrk_fail_1",
        thread_id=tid,
        kind="local",
        label="Lint check",
        task="Run lint",
        status="failed",
        status_message="Failed: timeout",
        error="Timed out waiting for linter",
        created_at=102.0,
    )
    w_other_thread = WorkerRecord(
        worker_id="wrk_other",
        thread_id="thr_elsewhere",
        kind="local",
        label="Other thread",
        task="Other",
        status="completed",
        summary="MUST NOT LEAK CROSS-THREAD",
        created_at=103.0,
    )
    for rec in (w_running, w_done, w_failed, w_other_thread):
        wm._workers[rec.worker_id] = rec

    # Peek with mark_delivered=False leaves delivered_to_thread False.
    peek = wm.active_summary_for_thread(tid, mark_delivered=False)
    assert "wrk_run_1" in peek
    assert "wrk_done_1" in peek
    assert "FINDING:" in peek
    assert "TAIL_MARKER" in peek
    assert "[truncated]" not in peek
    assert "wrk_fail_1" in peek
    assert "Timed out waiting for linter" in peek
    assert "MUST NOT LEAK CROSS-THREAD" not in peek
    assert w_done.delivered_to_thread is False
    assert w_failed.delivered_to_thread is False

    # Default call (as used by web.py on the next user turn) delivers once and marks delivered.
    first_turn = wm.active_summary_for_thread(tid)
    assert "wrk_run_1" in first_turn
    assert "wrk_done_1" in first_turn
    assert "wrk_fail_1" in first_turn
    assert w_done.delivered_to_thread is True
    assert w_failed.delivered_to_thread is True
    assert w_other_thread.delivered_to_thread is False

    # Next turn: completed/failed workers are NOT repeated; only still-running worker remains.
    second_turn = wm.active_summary_for_thread(tid)
    assert "wrk_run_1" in second_turn
    assert "wrk_done_1" not in second_turn
    assert "wrk_fail_1" not in second_turn

    # Once running worker finishes and is consumed, subsequent turn returns empty string.
    w_running.status = "completed"
    w_running.summary = "Logs indexed cleanly."
    third_turn = wm.active_summary_for_thread(tid)
    assert "wrk_run_1" in third_turn
    assert "Logs indexed cleanly." in third_turn
    assert wm.active_summary_for_thread(tid) == ""

    # Verify _on_worker_completed on an idle thread leaves delivered_to_thread=False,
    # whereas steering an active turn marks delivered_to_thread=True.
    daemon = SykeDaemon("alice")
    tm = ThreadManager(tmp_path / "threads.sqlite")
    daemon._thread_manager = tm
    tm.create_thread(thread_id=tid, title="Continuity")

    idle_rec = WorkerRecord(
        worker_id="wrk_idle_done",
        thread_id=tid,
        kind="local",
        label="Idle done",
        task="Task",
        status="completed",
        summary="Idle result for next turn.",
    )
    daemon._on_worker_completed(idle_rec)
    assert idle_rec.delivered_to_thread is False

    # Active thread steering delivers directly into live session -> delivered_to_thread=True.
    steered_messages: list[str] = []

    class _SteerableRuntime:
        is_alive = True

        def follow_up(self, text: str, *, timeout: float = 5.0) -> None:
            del timeout
            steered_messages.append(text)

    tm.begin_active_turn(tid, msg_id="m_active", cancel_event=threading.Event())
    tm.attach_active_runtime(tid, _SteerableRuntime())
    active_rec = WorkerRecord(
        worker_id="wrk_steered_done",
        thread_id=tid,
        kind="local",
        label="Steered done",
        task="Task",
        status="completed",
        summary="Steered directly into live turn.",
    )
    daemon._on_worker_completed(active_rec)
    assert active_rec.delivered_to_thread is True
    assert any("Steered directly into live turn." in m for m in steered_messages)

    # Synchronous wait=True spawn marks delivered_to_thread=True automatically.
    wm_sync = WorkerManager(
        user_id="alice",
        peer_ask_fn=lambda _req: {"ok": True, "status": "completed", "answer": "sync answer"},
    )
    sync_out = wm_sync.spawn(task="Sync peer ask", thread_id=tid, on_peer="peer-node", wait=True)
    assert sync_out["status"] == "completed"
    # Wait briefly to ensure background thread finished cleanup if needed.
    time.sleep(0.01)
    assert wm_sync.active_summary_for_thread(tid) == ""


def test_remote_phone_thread_passes_active_workers_summary_and_marks_delivered(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-6 (phone/remote): _run_local_sidekick_ask injects active_workers_summary
    into pi_ask on interactive remote threads so phone follow-ups remember async
    completed workers, and marks them delivered so they are not repeated.
    """
    from contextlib import nullcontext

    from syke.net.sync import _run_local_sidekick_ask, set_worker_manager

    tid = "thr-phone-worker-continuity"
    wm = WorkerManager(user_id="alice")
    wm._workers["wrk_remote_done"] = WorkerRecord(
        worker_id="wrk_remote_done",
        thread_id=tid,
        kind="peer",
        label="Ask peer-b",
        task="Check CI build status",
        target_peer="peer-b",
        status="completed",
        summary="Found 3 passing build logs and 1 flaky lint warning.",
        delivered_to_thread=False,
    )

    captured_calls: list[dict[str, Any]] = []

    def _fake_pi_ask(_db, _uid, question, **kwargs):
        captured_calls.append({"question": question, "kwargs": dict(kwargs)})
        return "CI build status is green with 1 flaky lint warning.", {"ok": True}

    monkeypatch.setattr("syke.cli_support.context.get_db", lambda _uid: nullcontext(object()))
    monkeypatch.setattr("syke.llm.backends.pi_ask.pi_ask", _fake_pi_ask)
    set_worker_manager(wm)
    try:
        res1 = _run_local_sidekick_ask(
            question="So is the build ready to ship?",
            user_id="alice",
            context_id=tid,
            home=tmp_path,
            interactive_thread=True,
            use_pool=True,
        )
        assert res1["ok"] is True
        assert len(captured_calls) == 1
        summary_1 = captured_calls[0]["kwargs"].get("active_workers_summary", "")
        assert "Found 3 passing build logs and 1 flaky lint warning." in summary_1
        assert wm._workers["wrk_remote_done"].delivered_to_thread is True

        # Next turn on the same phone thread must NOT repeat the already-delivered worker.
        res2 = _run_local_sidekick_ask(
            question="Great, any other warnings?",
            user_id="alice",
            context_id=tid,
            home=tmp_path,
            interactive_thread=True,
            use_pool=True,
        )
        assert res2["ok"] is True
        assert len(captured_calls) == 2
        assert "active_workers_summary" not in captured_calls[1]["kwargs"]
    finally:
        set_worker_manager(None)
