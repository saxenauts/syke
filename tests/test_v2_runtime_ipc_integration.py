"""Integration tests for V2 runtime IPC, peer ask normalization, daemon recovery,
Pi RPC idle-stream stall watchdog, and discovery health/search.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import pytest

from syke.cli_support.discovery import build_orientation_payload, search_capabilities
from syke.daemon.daemon import SykeDaemon
from syke.daemon.ipc import AMBIENT_SANDBOX_SCOPES, DaemonIpcServer, ScopedIpcRegistry
from syke.llm.pi_rpc import RpcEventStream
from syke.runtime.workers import WorkerManager


def _find_node_and_pi_modules(tmp_path: Path) -> tuple[Path, Path]:
    env_modules = os.environ.get("SYKE_TEST_PI_NODE_MODULES", "").strip()
    real_home: Path | None = None
    try:
        import pwd

        real_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    except Exception:
        real_home = None

    candidates = [
        Path(env_modules) if env_modules else None,
        Path.home() / ".syke" / "pi" / "node_modules",
        (real_home / ".syke" / "pi" / "node_modules") if real_home is not None else None,
    ]
    node_modules: Path | None = None
    for cand in candidates:
        if cand is not None and (cand / "@earendil-works" / "pi-coding-agent").is_dir():
            node_modules = cand
            break

    node_candidates = [
        (node_modules.parent.parent / "bin" / "node") if node_modules is not None else None,
        Path.home() / ".syke" / "bin" / "node",
        (real_home / ".syke" / "bin" / "node") if real_home is not None else None,
        Path(shutil.which("node") or "") if shutil.which("node") else None,
    ]
    node_bin = next(
        (p for p in node_candidates if p is not None and p.is_file() and os.access(p, os.X_OK)),
        None,
    )
    if node_bin is None:
        pytest.skip("Node.js runtime not found")

    if node_modules is None:
        # Minimal ESM stub so the real Node pi_tools.mjs <-> DaemonIpcServer IPC
        # test runs even on CI machines without a pre-installed Pi bundle.
        stub_bundle = (
            tmp_path
            / "stub_node_modules"
            / "@earendil-works"
            / "pi-coding-agent"
            / "dist"
            / "bundle"
            / "index.js"
        )
        stub_bundle.parent.mkdir(parents=True, exist_ok=True)
        stub_bundle.write_text(
            "const mk = (name) => () => ({ name, execute: async () => ({}) });\n"
            "export const createBashTool = mk('bash');\n"
            "export const createEditTool = mk('edit');\n"
            "export const createReadTool = mk('read');\n"
            "export const createWriteTool = mk('write');\n",
            encoding="utf-8",
        )
        node_modules = tmp_path / "stub_node_modules"

    return node_bin, node_modules


# ---------------------------------------------------------------------------
# 1. Real Node pi_tools.mjs -> real DaemonIpcServer round-trip (P0-1)
# ---------------------------------------------------------------------------


def test_pi_tools_call_daemon_ro_ipc_round_trip(tmp_path: Path) -> None:
    """Real Node pi_tools.mjs talks to real restricted DaemonIpcServer for
    both `record_admit` (`syke_remember`) and `worker_spawn` (`spawn_worker`).
    """
    node_bin, node_modules = _find_node_and_pi_modules(tmp_path)

    recorded_admits: list[dict[str, Any]] = []
    recorded_spawns: list[dict[str, Any]] = []

    def _record_admit_handler(req: dict[str, Any]) -> dict[str, Any]:
        recorded_admits.append(req)
        return {
            "ok": True,
            "record_id": "rec_test_001",
            "shared": False,
            "peers_notified": 0,
        }

    def _worker_spawn_handler(req: dict[str, Any]) -> dict[str, Any]:
        recorded_spawns.append(req)
        return {
            "ok": True,
            "worker_id": "wrk_test_001",
            "kind": "peer" if req.get("on_peer") else "local",
            "target_peer": req.get("on_peer"),
            "status": "completed" if req.get("wait") else "running",
            "summary": "Worker summary payload" if req.get("wait") else "",
        }

    registry = ScopedIpcRegistry()
    token = registry.register(
        scopes=AMBIENT_SANDBOX_SCOPES,
        hop_count=0,
        visited_pubkeys=("aa" * 32,),
    )
    # Keep Unix domain socket path short (macOS 104-byte sun_path limit).
    sock_dir = Path("/tmp") / f"syke-t-{os.getpid()}-{os.urandom(3).hex()}"
    sock_dir.mkdir(mode=0o700, exist_ok=True)
    sock_path = sock_dir / "r-test.sock"

    server = DaemonIpcServer(
        "alice",
        allow_privileged=False,
        socket_path=sock_path,
        token_registry=registry,
        record_admit_handler=_record_admit_handler,
        worker_spawn_handler=_worker_spawn_handler,
    )
    assert server.start() is True

    extension_root = tmp_path / "ext"
    extension_root.mkdir()
    (extension_root / "node_modules").symlink_to(node_modules, target_is_directory=True)
    shutil.copy2(
        Path(__file__).resolve().parents[1] / "syke" / "runtime" / "pi_tools.mjs",
        extension_root / "pi_tools.mjs",
    )
    harness = extension_root / "ipc-roundtrip.mjs"
    harness.write_text(
        r"""
import { callDaemonRoIpc, createSykeToolsExtension } from "./pi_tools.mjs";

const tools = [];
const ext = createSykeToolsExtension({
  getTurnContext: () => ({
    ipcToken: process.env.TEST_CTX_TOKEN,
    spaceId: "work",
    threadId: "th_abc123",
    waitWorkersDefault: false,
    askHop: 0,
    askVisited: "bbbb",
  }),
});
ext({ registerTool: (tool) => tools.push(tool) });

const remember = tools.find((t) => t.name === "syke_remember");
const spawnWorker = tools.find((t) => t.name === "spawn_worker");
if (!remember || !spawnWorker) {
  throw new Error(`Missing native tools: ${tools.map((t) => t.name).join(",")}`);
}

const remRes = await remember.execute("tc_1", {
  text: "Release window is Tuesdays",
  topic: "ops",
});

const spRes = await spawnWorker.execute("tc_2", {
  task: "Check build status on peer-b",
  on_peer: "peer-b",
  wait: true,
});

// Verify bad token is rejected cleanly by DaemonIpcServer.
let badTokenError = null;
try {
  await callDaemonRoIpc(
    { type: "record_admit", text: "should fail", share: false },
    { env: { ...process.env, SYKE_IPC_TOKEN: "bad-token" } },
  );
} catch (err) {
  badTokenError = String(err?.message || err);
}

process.stdout.write(JSON.stringify({
  rememberText: remRes.content?.[0]?.text || "",
  rememberDetails: remRes.details,
  spawnText: spRes.content?.[0]?.text || "",
  spawnDetails: spRes.details,
  badTokenError,
}));
""",
        encoding="utf-8",
    )

    try:
        completed = subprocess.run(
            [str(node_bin), str(harness)],
            cwd=tmp_path,
            env={
                **os.environ,
                "SYKE_USER": "alice",
                "SYKE_DAEMON_RO_SOCKET": str(sock_path),
                "TEST_CTX_TOKEN": token,
                "SYKE_TOOL_READONLY": "1",
                "SYKE_SANDBOX_DENY_NET": "0",
                "SYKE_SANDBOX_BACKEND": "restricted_js",
            },
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    finally:
        server.stop()
        shutil.rmtree(sock_dir, ignore_errors=True)

    assert completed.returncode == 0, completed.stderr
    out = json.loads(completed.stdout)
    assert "rec_test_001" in out["rememberText"]
    assert out["rememberDetails"]["record_id"] == "rec_test_001"
    assert out["spawnText"] == "Worker summary payload"
    assert out["spawnDetails"]["worker_id"] == "wrk_test_001"
    assert out["badTokenError"] is not None
    assert "ipc_token" in out["badTokenError"].lower()

    assert len(recorded_admits) == 1
    assert recorded_admits[0]["protocol"] == 1
    assert recorded_admits[0]["user_id"] == "alice"
    assert recorded_admits[0]["ipc_token"] == token
    assert recorded_admits[0]["text"] == "Release window is Tuesdays"
    assert recorded_admits[0]["topic"] == "ops"
    assert recorded_admits[0]["space_id"] == "work"

    assert len(recorded_spawns) == 1
    assert recorded_spawns[0]["protocol"] == 1
    assert recorded_spawns[0]["user_id"] == "alice"
    assert recorded_spawns[0]["ipc_token"] == token
    assert recorded_spawns[0]["task"] == "Check build status on peer-b"
    assert recorded_spawns[0]["on_peer"] == "peer-b"
    assert recorded_spawns[0]["thread_id"] == "th_abc123"
    assert recorded_spawns[0]["space_id"] == "work"
    assert recorded_spawns[0]["wait"] is True
    assert "aa" * 32 in recorded_spawns[0]["visited_pubkeys"]
    assert "bbbb" in recorded_spawns[0]["visited_pubkeys"]


# ---------------------------------------------------------------------------
# 2. _handle_ipc_peer_ask normalization & workers.py peer ask routing (P0-2)
# ---------------------------------------------------------------------------


def test_handle_ipc_peer_ask_normalizes_aliases_and_forwards_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    daemon = SykeDaemon("alice")
    captured: list[dict[str, Any]] = []

    def _fake_send_with_ctx(
        *,
        peer_needle: str,
        question: str,
        user_id: str,
        wait_s: float = 120.0,
        ack_timeout_s: float = 8.0,
        queue_if_asleep: bool = True,
        ttl_s: int = 3600,
        hop_count_override: int | None = None,
        visited_pubkeys: list[str] | None = None,
        allow_ipc_fallback: bool = True,
        page_context: dict[str, str] | None = None,
        conversation: list[dict[str, Any]] | None = None,
        thinking_level: str | None = None,
        context_id: str | None = None,
    ) -> dict[str, Any]:
        captured.append(
            {
                "peer_needle": peer_needle,
                "question": question,
                "user_id": user_id,
                "wait_s": wait_s,
                "ack_timeout_s": ack_timeout_s,
                "queue_if_asleep": queue_if_asleep,
                "ttl_s": ttl_s,
                "hop_count_override": hop_count_override,
                "visited_pubkeys": visited_pubkeys,
                "allow_ipc_fallback": allow_ipc_fallback,
                "page_context": page_context,
                "conversation": conversation,
                "thinking_level": thinking_level,
                "context_id": context_id,
            }
        )
        return {"job_id": "ask_1", "status": "completed", "answer": "all green"}

    monkeypatch.setattr("syke.net.ask_remote.send_remote_peer_ask", _fake_send_with_ctx)

    # Case A: web.py-style keys (`peer`, `wait_s=0.0`, `conversation`, `page_context`, `thinking_level`, `thread_id`)
    res1 = daemon._handle_ipc_peer_ask(
        {
            "peer": "peer-b",
            "question": "What changed?",
            "wait_s": 0.0,
            "ack_timeout_s": 0.0,
            "conversation": [{"role": "user", "text": "prior"}],
            "page_context": {"page_id": "pg1", "title": "Report"},
            "thinking_level": "HIGH",
            "thread_id": "th_from_web",
        }
    )
    assert res1["answer"] == "all green"
    assert captured[-1]["peer_needle"] == "peer-b"
    assert captured[-1]["wait_s"] == 0.0
    assert captured[-1]["ack_timeout_s"] == 0.0
    assert captured[-1]["conversation"] == [{"role": "user", "text": "prior"}]
    assert captured[-1]["page_context"] == {"page_id": "pg1", "title": "Report"}
    assert captured[-1]["thinking_level"] == "high"
    assert captured[-1]["context_id"] == "th_from_web"
    assert captured[-1]["allow_ipc_fallback"] is False

    # Case B: worker/legacy-style keys (`peer_needle`, `timeout`, `context_id`, `hop_count`)
    res2 = daemon._handle_ipc_peer_ask(
        {
            "peer_needle": "peer-c",
            "question": "Check logs",
            "timeout": 45.0,
            "context_id": "th_ctx_9",
            "hop_count": 1,
            "visited_pubkeys": ["ABCD"],
        }
    )
    assert res2["status"] == "completed"
    assert captured[-1]["peer_needle"] == "peer-c"
    assert captured[-1]["wait_s"] == 45.0
    assert captured[-1]["context_id"] == "th_ctx_9"
    assert captured[-1]["hop_count_override"] == 1
    assert captured[-1]["visited_pubkeys"] == ["abcd"]

    # Case C: send_remote_peer_ask without a `context_id` parameter still succeeds cleanly
    no_ctx_calls: list[dict[str, Any]] = []

    def _fake_send_no_ctx(
        *,
        peer_needle: str,
        question: str,
        user_id: str,
        wait_s: float = 120.0,
        ack_timeout_s: float = 8.0,
        queue_if_asleep: bool = True,
        ttl_s: int = 3600,
        hop_count_override: int | None = None,
        visited_pubkeys: list[str] | None = None,
        allow_ipc_fallback: bool = True,
        page_context: dict[str, str] | None = None,
        conversation: list[dict[str, Any]] | None = None,
        thinking_level: str | None = None,
    ) -> dict[str, Any]:
        no_ctx_calls.append({"peer_needle": peer_needle, "question": question})
        return {"job_id": "ask_2", "status": "completed", "answer": "ok"}

    monkeypatch.setattr("syke.net.ask_remote.send_remote_peer_ask", _fake_send_no_ctx)
    res3 = daemon._handle_ipc_peer_ask(
        {"peer": "peer-d", "question": "Ping?", "context_id": "th_ignored_safely"}
    )
    assert res3["answer"] == "ok"
    assert no_ctx_calls == [{"peer_needle": "peer-d", "question": "Ping?"}]


def test_worker_manager_peer_worker_uses_normalized_keys_and_real_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_fn_payloads: list[dict[str, Any]] = []

    def _peer_fn(req: dict[str, Any]) -> dict[str, Any]:
        seen_fn_payloads.append(req)
        return {"status": "completed", "answer": "peer-b says hi"}

    wm = WorkerManager(user_id="alice", peer_ask_fn=_peer_fn)
    out = wm.spawn(
        task="What is running?",
        thread_id="th_peer_1",
        on_peer="peer-b",
        wait=True,
        hop_count=1,
        visited_pubkeys=["pk1"],
        timeout=90.0,
    )
    assert out["status"] == "completed"
    assert out["summary"] == "peer-b says hi"
    assert len(seen_fn_payloads) == 1
    assert seen_fn_payloads[0] == {
        "peer_needle": "peer-b",
        "question": "What is running?",
        "wait_s": 90.0,
        "context_id": "th_peer_1",
        "hop_count": 1,
        "visited_pubkeys": ["pk1"],
    }

    # Without peer_ask_fn, WorkerManager must call real send_remote_peer_ask (not removed ask_peer).
    fallback_calls: list[dict[str, Any]] = []

    def _fake_send_remote(**kwargs: Any) -> dict[str, Any]:
        fallback_calls.append(kwargs)
        return {"status": "completed", "answer": "fallback ok"}

    monkeypatch.setattr("syke.net.ask_remote.send_remote_peer_ask", _fake_send_remote)
    wm_fallback = WorkerManager(user_id="alice", peer_ask_fn=None)
    out2 = wm_fallback.spawn(
        task="Check disk space",
        thread_id="th_peer_2",
        on_peer="peer-c",
        wait=True,
        hop_count=0,
        visited_pubkeys=["pk0"],
        timeout=60.0,
    )
    assert out2["status"] == "completed"
    assert out2["summary"] == "fallback ok"
    assert len(fallback_calls) == 1
    assert fallback_calls[0]["peer_needle"] == "peer-c"
    assert fallback_calls[0]["question"] == "Check disk space"
    assert fallback_calls[0]["user_id"] == "alice"
    assert fallback_calls[0]["wait_s"] == 60.0
    assert fallback_calls[0]["hop_count_override"] == 0
    assert fallback_calls[0]["visited_pubkeys"] == ["pk0"]
    assert fallback_calls[0]["allow_ipc_fallback"] is False


# ---------------------------------------------------------------------------
# 3. Daemon synthesis-only recovery keeps pools & workers alive (P0-7)
# ---------------------------------------------------------------------------


def test_daemon_synthesis_recovery_leaves_pools_and_workers_alive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    daemon = SykeDaemon("alice")
    pid_path = tmp_path / "daemon.pid"
    monkeypatch.setattr("syke.daemon.daemon.PIDFILE", pid_path)

    fake_worker_manager = Mock()
    daemon._worker_manager = fake_worker_manager
    daemon._pi_runtime = SimpleNamespace(status=lambda: {"alive": False})

    restarted_runtime = SimpleNamespace(status=lambda: {"alive": True}, _process=None)

    with (
        patch("syke.runtime.pool.stop_runtime_pools") as stop_pools,
        patch("syke.runtime.stop_pi_runtime") as stop_synth,
        patch.object(
            daemon,
            "_start_pi_runtime",
            side_effect=lambda **kw: setattr(daemon, "_pi_runtime", restarted_runtime),
        ) as start_synth,
    ):
        daemon._ensure_process_markers()

    stop_synth.assert_called_once()
    start_synth.assert_called_once_with(prewarm_foreground=False)
    stop_pools.assert_not_called()
    fake_worker_manager.stop_all.assert_not_called()
    assert daemon._pi_runtime is restarted_runtime

    # Full shutdown (`_stop_pi_runtime()`) MUST still stop pools, workers, and synthesis.
    with (
        patch("syke.runtime.pool.stop_runtime_pools") as stop_pools_shutdown,
        patch("syke.runtime.stop_pi_runtime") as stop_synth_shutdown,
    ):
        daemon._stop_pi_runtime()

    stop_pools_shutdown.assert_called_once()
    fake_worker_manager.stop_all.assert_called_once()
    stop_synth_shutdown.assert_called_once()
    assert daemon._pi_runtime is None


# ---------------------------------------------------------------------------
# 4. Pi RPC idle-stream stall watchdog (P0-7)
# ---------------------------------------------------------------------------


def test_rpc_stream_idle_stall_watchdog_triggers_when_no_tool_active() -> None:
    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "r", encoding="utf-8")
    writer = os.fdopen(w_fd, "w", encoding="utf-8")
    stream = RpcEventStream(reader, idle_timeout_s=0.15)
    stream.start()
    try:
        t0 = time.monotonic()
        with pytest.raises(TimeoutError, match="Pi upstream stream stalled with no events"):
            stream.wait(timeout=10.0)
        elapsed = time.monotonic() - t0
        assert elapsed < 1.5, f"Stall watchdog took too long ({elapsed:.2f}s)"
        assert stream.stalled is True
        assert stream.error is not None and "stalled" in stream.error
    finally:
        writer.close()
        reader.close()


def test_rpc_stream_idle_stall_watchdog_paused_during_active_tool_execution() -> None:
    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "r", encoding="utf-8")
    writer = os.fdopen(w_fd, "w", encoding="utf-8")
    # Write tool_execution_start before starting the stream so CI thread-scheduling
    # latency on loaded macOS runners cannot trip the watchdog before the tool starts.
    writer.write(
        json.dumps(
            {
                "type": "tool_execution_start",
                "toolCallId": "call_long_1",
                "toolName": "bash",
                "args": {"command": "sleep 0.5"},
            }
        )
        + "\n"
    )
    writer.flush()
    stream = RpcEventStream(reader, idle_timeout_s=0.20)
    stream.start()

    def _drive_tool_then_settle() -> None:
        # Silent for >2.5x idle_timeout_s while tool is running!
        time.sleep(0.52)
        writer.write(
            json.dumps(
                {
                    "type": "tool_execution_end",
                    "toolCallId": "call_long_1",
                    "toolName": "bash",
                }
            )
            + "\n"
        )
        writer.flush()
        time.sleep(0.03)
        writer.write(json.dumps({"type": "agent_settled"}) + "\n")
        writer.flush()

    driver = threading.Thread(target=_drive_tool_then_settle, daemon=True)
    driver.start()
    try:
        settled = stream.wait(timeout=5.0)
        assert settled is True
        assert stream.stalled is False
        assert stream.active_tool_count == 0
    finally:
        driver.join(timeout=2.0)
        writer.close()
        reader.close()


def test_rpc_stream_idle_stall_watchdog_triggers_after_tool_ends_and_upstream_stalls() -> None:
    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "r", encoding="utf-8")
    writer = os.fdopen(w_fd, "w", encoding="utf-8")
    writer.write(
        json.dumps(
            {
                "type": "tool_execution_start",
                "toolCallId": "call_2",
                "toolName": "read",
            }
        )
        + "\n"
    )
    writer.flush()
    stream = RpcEventStream(reader, idle_timeout_s=0.20)
    stream.start()

    def _drive_tool_then_hang() -> None:
        time.sleep(0.32)
        writer.write(
            json.dumps(
                {
                    "type": "tool_execution_end",
                    "toolCallId": "call_2",
                    "toolName": "read",
                }
            )
            + "\n"
        )
        writer.flush()
        # Upstream never responds after tool_execution_end!

    driver = threading.Thread(target=_drive_tool_then_hang, daemon=True)
    driver.start()
    try:
        t0 = time.monotonic()
        with pytest.raises(TimeoutError, match="Pi upstream stream stalled with no events"):
            stream.wait(timeout=10.0)
        elapsed = time.monotonic() - t0
        assert elapsed >= 0.45, f"Watchdog fired prematurely during tool run ({elapsed:.2f}s)"
        assert elapsed < 2.5
        assert stream.stalled is True
    finally:
        driver.join(timeout=2.0)
        writer.close()
        reader.close()


def test_rpc_stream_preserves_l74_sleep_interrupted_detection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "r", encoding="utf-8")
    writer = os.fdopen(w_fd, "w", encoding="utf-8")
    stream = RpcEventStream(reader, idle_timeout_s=180.0)
    stream.start()

    wall_values = iter([1000.0, 1000.0, 1120.0, 1120.0])
    mono_values = iter([50.0, 50.0, 50.1, 50.1])
    monkeypatch.setattr("syke.llm.pi_rpc.time.time", lambda: next(wall_values, 1120.0))
    monkeypatch.setattr("syke.llm.pi_rpc.time.monotonic", lambda: next(mono_values, 50.1))
    monkeypatch.setattr(stream._done, "wait", lambda timeout=None: False)
    try:
        settled = stream.wait(timeout=10.0)
        assert settled is False
        assert stream.sleep_interrupted is True
        assert stream.stalled is False
    finally:
        writer.close()
        reader.close()


# ---------------------------------------------------------------------------
# 5. Discovery stale filesystem-access.json health & spaces search (P1-1)
# ---------------------------------------------------------------------------


def test_discovery_stale_filesystem_access_not_false_red_and_spaces_searchable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Prepare a healthy minimal local Syke home.
    monkeypatch.delenv("SYKE_PI_AGENT_DIR", raising=False)
    monkeypatch.delenv("SYKE_PROVIDER", raising=False)
    monkeypatch.delenv("SYKE_DAEMON_RO_SOCKET", raising=False)
    monkeypatch.delenv("SYKE_TOOL_SANDBOX_PROFILE", raising=False)
    (tmp_path / ".syke" / "pi-agent").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".syke" / "pi-agent" / "settings.json").write_text(
        json.dumps({"defaultProvider": "openai", "defaultModel": "gpt-5.4"}),
        encoding="utf-8",
    )
    (tmp_path / ".syke" / "workspace").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".syke" / "workspace" / "syke.db").write_bytes(b"sqlite")
    (tmp_path / ".config" / "syke").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".config" / "syke" / "daemon.pid").write_text(str(os.getpid()), encoding="utf-8")

    # Write an old timed-out filesystem-access.json (runtime_identity: null, status: blocked).
    control_dir = tmp_path / ".syke" / "control"
    control_dir.mkdir(parents=True, exist_ok=True)
    fs_file = control_dir / "filesystem-access.json"
    fs_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "checked_at": "2026-01-01T00:00:00+00:00",
                "runtime_identity": None,
                "folders": {},
                "error": "macOS folder check did not finish within 300 seconds",
                "applicable": True,
                "ok": False,
                "status": "blocked",
                "detail": "protected-folder check failed: timed out",
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr("syke.cli_support.discovery.sys.platform", "darwin")
    card = build_orientation_payload(
        "alice",
        home=tmp_path,
        write_cache=False,
        allow_ipc_fallback=False,
    )
    assert card["data"]["health"]["ok"] is True
    assert card["data"]["health"]["warnings"] == []

    # When runtime_identity MATCHES current runtime and a folder is denied -> real blocked warning!
    fake_identity = {
        "python": {"resolved_path": "/usr/bin/python3", "sha256": "a" * 64},
        "node": {"resolved_path": "/usr/bin/node", "sha256": "b" * 64},
    }
    monkeypatch.setattr(
        "syke.runtime.macos_filesystem_access._current_runtime_identity",
        lambda: fake_identity,
    )
    fs_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "checked_at": "2026-01-02T00:00:00+00:00",
                "runtime_identity": fake_identity,
                "folders": {
                    "Desktop": {"ok": True, "status": "granted"},
                    "Documents": {"ok": False, "status": "denied"},
                    "Downloads": {"ok": True, "status": "granted"},
                },
                "applicable": True,
                "ok": False,
                "status": "blocked",
            }
        ),
        encoding="utf-8",
    )
    blocked_card = build_orientation_payload(
        "alice",
        home=tmp_path,
        write_cache=False,
        allow_ipc_fallback=False,
    )
    assert blocked_card["data"]["health"]["ok"] is False
    assert any(
        "Protected folders blocked" in w and "Documents" in w
        for w in blocked_card["data"]["health"]["warnings"]
    )

    # `syke --search spaces` cleanly discovers `syke setup spaces`.
    search_res = search_capabilities("spaces", home=tmp_path)
    assert search_res["ok"] is True
    commands = [m["command"] for m in search_res["matches"]]
    assert any("syke setup spaces" in cmd for cmd in commands), commands
    assert "syke setup spaces" in commands[0]
