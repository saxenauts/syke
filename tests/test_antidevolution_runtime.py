"""Regression tests for runtime, Pi host, pool, and adapter fixes.

Covers:
- P0-4: Warm pool `turnContext` reset on every turn and on `pi_ask` teardown.
- P1-1: Idle-stream stall `TimeoutError` kills wedged Pi, preserves L43 partial output,
  and discards the dead slot from the warm pool.
- P1-2: `pi_host.mjs` `session_before_compact` calls `getApiKeyAndHeaders(ctx.model)`
  and passes all 6 positional arguments to `compact(...)`.
- P1-4: `thinking_level` preservation across `new_session` / `switch_session` in both
  `pi_host.mjs` and `pi_client.py`.
- P1-5: `pi_ask` forwards `selected_sources` to `build_foreground_turn_bundle`.
- Seam #5: `PiRuntime.start()` terminates spawned subprocess on startup failure.
- Claude Desktop Adapter: `adapter-claude-desktop.md` documents LevelDB WAL and Blink IDB
  `\\xff\\x11\\x02` Snappy framing cleanly and portably.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from syke.daemon.ipc import ScopedIpcRegistry
from syke.llm import pi_client
from syke.llm.backends import pi_ask as pi_ask_module
from syke.llm.pi_client import PiCycleResult, PiLaunchBinding, PiRuntime
from syke.llm.pi_rpc import RpcEventStream
from syke.observe.seeds import get_seed_adapter_md_path
from syke.runtime import workspace as workspace_module
from syke.runtime.pool import SykeRuntimePools

REPO_ROOT = Path(__file__).resolve().parents[1]
PI_HOST_PATH = REPO_ROOT / "syke" / "runtime" / "pi_host.mjs"


def _find_node_binary() -> Path:
    real_home: Path | None = None
    try:
        import pwd

        real_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    except Exception:
        real_home = None

    candidates = [
        Path.home() / ".syke" / "bin" / "node",
        (real_home / ".syke" / "bin" / "node") if real_home is not None else None,
        Path(shutil.which("node") or "") if shutil.which("node") else None,
    ]
    node_bin = next(
        (p for p in candidates if p is not None and p.is_file() and os.access(p, os.X_OK)),
        None,
    )
    if node_bin is None:
        pytest.skip("Node.js runtime not found")
    return node_bin


def _make_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    provider: str = "openai",
    model: str = "gpt-5.4",
    thinking_level: str | None = "medium",
) -> PiRuntime:
    monkeypatch.setattr(
        pi_client,
        "resolve_pi_launch_binding",
        lambda model_override=None: PiLaunchBinding(
            provider=provider,
            model=model_override or model,
        ),
    )
    return PiRuntime(
        workspace_dir=tmp_path / "workspace",
        session_dir=tmp_path / "control" / "sessions",
        model=model,
        thinking_level=thinking_level,
    )


class _SimpleStream:
    """Minimal synchronous stream double for PiRuntime unit tests."""

    def __init__(self, *, output: str = "ok") -> None:
        self._output = output
        self.events: list[dict[str, Any]] = []
        self.error: str | None = None
        self.closed = False
        self.aborted = False
        self.sleep_interrupted = False
        self.stalled = False
        self.stall_error: str | None = None
        self.callback = None

    def set_callback(self, callback: Any) -> None:
        self.callback = callback

    def reset(self) -> None:
        return None

    def rearm(self) -> None:
        return None

    def wait(self, timeout: float | None = None, **_kwargs: Any) -> bool:
        del timeout
        return True

    def get_output(self) -> str:
        return self._output

    def get_thinking_chunks(self) -> list[str]:
        return []

    def get_tool_invocations(self) -> list[dict[str, Any]]:
        return []

    def get_usage(self) -> dict[str, int | float | None]:
        return {
            "input_tokens": 10,
            "output_tokens": 5,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "cost_usd": 0.001,
        }

    def get_message_metadata(self) -> dict[str, str | None]:
        return {
            "provider": "openai",
            "model": "gpt-5.4",
            "response_id": "resp-1",
            "stop_reason": "stop",
        }

    def get_assistant_error(self) -> str | None:
        return None


def _ok_cycle_result(*, session_file: str = "/tmp/sess.jsonl") -> PiCycleResult:
    return PiCycleResult(
        status="completed",
        output="done",
        thinking=[],
        tool_calls=[],
        events=[],
        num_turns=1,
        duration_ms=10,
        input_tokens=10,
        output_tokens=5,
        cache_read_tokens=0,
        cache_write_tokens=0,
        cost_usd=0.001,
        provider="openai",
        response_model="gpt-5.4",
        response_id="resp-1",
        stop_reason="stop",
        session_id="sess-1",
        session_file=session_file,
        session_name="syke:thread:th-1",
        error=None,
    )


# ---------------------------------------------------------------------------
# P0-4: Warm pool turnContext isolation in pi_client.py & pi_ask.py
# ---------------------------------------------------------------------------


def test_pi_client_resets_turn_context_on_every_turn_including_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = _make_runtime(tmp_path, monkeypatch)
    runtime._process = SimpleNamespace(poll=lambda: None)  # type: ignore[assignment]
    runtime._stream = _SimpleStream()  # type: ignore[assignment]
    runtime._bundled_host_active = True

    requests: list[dict[str, Any]] = []
    monkeypatch.setattr(runtime, "_send", lambda _payload: None)
    monkeypatch.setattr(runtime, "get_session_stats", lambda timeout=10.0: {})
    monkeypatch.setattr(
        runtime,
        "_send_request",
        lambda cmd, timeout=30.0: requests.append(cmd) or {},
    )

    first_ctx = {
        "customPrompt": "custom-1",
        "sections": {"syke_memory": "space-secret"},
        "spaceId": "work",
        "threadId": "th-1",
        "ipcToken": "tok-1",
    }
    res1 = runtime.prompt("First turn", timeout=5.0, turn_context=first_ctx)
    assert res1.ok

    res2 = runtime.prompt("Second turn without context", timeout=5.0, turn_context=None)
    assert res2.ok

    turn_ctx_cmds = [cmd for cmd in requests if cmd.get("type") == "set_turn_context"]
    assert turn_ctx_cmds == [
        {"type": "set_turn_context", "context": first_ctx, "reset": True},
        {"type": "set_turn_context", "context": {}, "reset": True},
    ]


def test_pi_ask_resets_turn_context_in_finally_before_pool_release(
    db,
    user_id: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_root = tmp_path / "workspace"
    session_dir = tmp_path / "control" / "sessions"
    workspace_root.mkdir(parents=True)
    session_dir.mkdir(parents=True)

    timeline: list[tuple[str, Any]] = []
    registry = ScopedIpcRegistry()

    class _PooledStubRuntime:
        def __init__(self, **_kwargs: Any) -> None:
            self.is_alive = False
            self._bundled_host_active = True

        def start(self, **_kwargs: Any) -> None:
            self.is_alive = True

        def stop(self) -> None:
            self.is_alive = False

        def set_turn_context(
            self, context: dict[str, Any], *, reset: bool = False, timeout: float = 5.0
        ) -> dict[str, Any]:
            timeline.append(("set_turn_context", {"context": context, "reset": reset}))
            return {"applied": True}

        def prompt(self, _text: str, **kwargs: Any) -> PiCycleResult:
            timeline.append(("prompt", kwargs.get("turn_context")))
            return _ok_cycle_result()

    monkeypatch.setattr(workspace_module, "WORKSPACE_ROOT", workspace_root)
    monkeypatch.setattr(workspace_module, "SESSIONS_DIR", session_dir)
    monkeypatch.setattr("syke.runtime.pool.PiRuntime", _PooledStubRuntime)
    monkeypatch.setattr(
        "syke.runtime.pool.resolve_pi_launch_binding",
        lambda _model=None: PiLaunchBinding(provider="openai", model="gpt-5.4"),
    )
    monkeypatch.setattr("syke.runtime.sandbox.sandbox_available", lambda: True)
    monkeypatch.setattr(
        "syke.daemon.ipc.get_active_scoped_registry",
        lambda _uid: (registry, tmp_path / "daemon-ro.sock"),
    )
    monkeypatch.setattr(pi_ask_module, "get_selected_sources", lambda _uid: ())

    pools = SykeRuntimePools()
    orig_release = pools.foreground._release

    def _tracked_release(slot: Any, *, discard: bool = False) -> None:
        timeline.append(("pool_release", {"discard": discard}))
        orig_release(slot, discard=discard)

    monkeypatch.setattr(pools.foreground, "_release", _tracked_release)
    monkeypatch.setattr("syke.runtime.pool.get_runtime_pools", lambda: pools)

    try:
        answer, meta = pi_ask_module.pi_ask(
            db,
            user_id,
            "Check status",
            interactive_thread=True,
            use_pool=True,
            space_id="work",
            context_id="th-1",
            timeout=10.0,
        )
        assert answer == "done"
        assert meta["error"] is None

        # Verify reset happened with reset=True BEFORE pool release!
        reset_idx = next(
            i
            for i, (ev, payload) in enumerate(timeline)
            if ev == "set_turn_context" and payload == {"context": {}, "reset": True}
        )
        release_idx = next(i for i, (ev, _) in enumerate(timeline) if ev == "pool_release")
        assert reset_idx < release_idx

        # Also verify reset still runs in finally when there is NO active IPC registry.
        timeline.clear()
        monkeypatch.setattr("syke.daemon.ipc.get_active_scoped_registry", lambda _uid: None)
        answer2, _ = pi_ask_module.pi_ask(
            db,
            user_id,
            "Second pooled turn without registry",
            interactive_thread=True,
            use_pool=True,
            space_id="personal",
            context_id="th-2",
            timeout=10.0,
        )
        assert answer2 == "done"
        assert ("set_turn_context", {"context": {}, "reset": True}) in timeline
        reset_idx2 = timeline.index(("set_turn_context", {"context": {}, "reset": True}))
        release_idx2 = next(i for i, (ev, _) in enumerate(timeline) if ev == "pool_release")
        assert reset_idx2 < release_idx2
    finally:
        pools.stop_all()


# ---------------------------------------------------------------------------
# P1-1: Idle-stream stall TimeoutError kills wedged Pi, preserves L43, discards pool slot
# ---------------------------------------------------------------------------


def test_idle_stream_stall_kills_wedged_pi_preserves_l43_and_discards_pool_slot(
    db,
    user_id: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_root = tmp_path / "workspace"
    session_dir = tmp_path / "control" / "sessions"
    workspace_root.mkdir(parents=True)
    session_dir.mkdir(parents=True)

    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "r", encoding="utf-8")
    writer = os.fdopen(w_fd, "w", encoding="utf-8")

    class _FakeLiveProcess:
        def __init__(self) -> None:
            self.pid = 424242
            self.stdin = io.BytesIO()
            self._rc: int | None = None
            self.terminated = False
            self.killed = False

        def poll(self) -> int | None:
            return self._rc

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            if self._rc is None:
                raise subprocess.TimeoutExpired(cmd="pi", timeout=0.2)
            return self._rc

        def terminate(self) -> None:
            self.terminated = True
            self._rc = -15

        def kill(self) -> None:
            self.killed = True
            self._rc = -9

    fake_proc = _FakeLiveProcess()
    real_stream = RpcEventStream(reader, idle_timeout_s=0.12)
    real_stream.start()

    monkeypatch.setattr(
        pi_client,
        "resolve_pi_launch_binding",
        lambda model_override=None: PiLaunchBinding(
            provider="openai", model=model_override or "gpt-5.4"
        ),
    )
    monkeypatch.setattr(
        "syke.runtime.pool.resolve_pi_launch_binding",
        lambda model_override=None: PiLaunchBinding(
            provider="openai", model=model_override or "gpt-5.4"
        ),
    )
    monkeypatch.setattr("syke.runtime.sandbox.sandbox_available", lambda: True)
    monkeypatch.setattr(workspace_module, "WORKSPACE_ROOT", workspace_root)
    monkeypatch.setattr(workspace_module, "SESSIONS_DIR", session_dir)
    monkeypatch.setattr(pi_ask_module, "get_selected_sources", lambda _uid: ())
    monkeypatch.setattr("syke.daemon.ipc.get_active_scoped_registry", lambda _uid: None)

    runtime = PiRuntime(
        workspace_dir=workspace_root,
        session_dir=session_dir,
        model="gpt-5.4",
        thinking_level="high",
    )

    def _fake_start(*, thinking_level: str | None = None) -> None:
        runtime._process = fake_proc  # type: ignore[assignment]
        runtime._stream = real_stream
        runtime._active_thinking_level = thinking_level or "high"
        runtime._bundled_host_active = False

    def _fake_send(payload: dict[str, Any]) -> None:
        if payload.get("type") == "prompt":
            # Emit partial assistant text, then stall silently without agent_settled!
            def _emit_partial_then_stall() -> None:
                writer.write(
                    json.dumps(
                        {
                            "type": "message_update",
                            "assistantMessageEvent": {
                                "type": "text_delta",
                                "delta": "Partial answer before upstream stall.",
                            },
                        }
                    )
                    + "\n"
                )
                writer.flush()

            threading.Thread(target=_emit_partial_then_stall, daemon=True).start()

    monkeypatch.setattr(runtime, "start", _fake_start)
    monkeypatch.setattr(runtime, "_send", _fake_send)
    monkeypatch.setattr(runtime, "new_session", lambda **_kwargs: {"cancelled": False})
    monkeypatch.setattr(runtime, "set_session_name", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        runtime,
        "get_state",
        lambda **_kwargs: {
            "sessionId": "sess-stall",
            "sessionFile": str(session_dir / "sess-stall.jsonl"),
            "sessionName": "syke:thread:th-stall",
            "thinkingLevel": "high",
        },
    )

    monkeypatch.setattr("syke.runtime.pool.PiRuntime", lambda **_kwargs: runtime)
    pools = SykeRuntimePools()
    monkeypatch.setattr("syke.runtime.pool.get_runtime_pools", lambda: pools)

    try:
        answer, metadata = pi_ask_module.pi_ask(
            db,
            user_id,
            "Explain the outage",
            interactive_thread=True,
            use_pool=True,
            context_id="th-stall",
            timeout=10.0,
        )

        # L43: partial output preserved cleanly with truncated=True and stall error.
        assert answer == "Partial answer before upstream stall."
        assert metadata.get("truncated") is True
        assert isinstance(metadata.get("error"), str)
        assert "stalled" in str(metadata["error"])
        assert real_stream.stalled is True
        assert real_stream.stall_error is not None and "stalled" in real_stream.stall_error

        # Wedged Pi process was killed via _stop_locked() and discarded from warm pool!
        assert fake_proc.terminated is True
        assert runtime.is_alive is False
        assert pools.foreground.status()["alive"] == 0
        assert len(pools.foreground._slots) == 0
    finally:
        pools.stop_all()
        writer.close()
        reader.close()


def test_idle_stream_stall_during_provider_retry_stops_wedged_pi(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = _make_runtime(tmp_path, monkeypatch)
    stopped = []

    class _RetryStallStream(_SimpleStream):
        def __init__(self) -> None:
            super().__init__(output="Partial retry output")
            self.calls = 0

        def wait(self, timeout: float | None = None, **_kwargs: Any) -> bool:
            del timeout
            self.calls += 1
            if self.calls == 1:
                return True
            self.stalled = True
            self.stall_error = "Pi upstream stream stalled during retry"
            raise TimeoutError(self.stall_error)

        def get_assistant_error(self) -> str | None:
            return "502 bad gateway" if self.calls == 1 else None

    runtime._process = SimpleNamespace(poll=lambda: None)  # type: ignore[assignment]
    runtime._stream = _RetryStallStream()  # type: ignore[assignment]
    monkeypatch.setattr(runtime, "_send", lambda _payload: None)
    monkeypatch.setattr(runtime, "get_session_stats", lambda timeout=10.0: {})
    monkeypatch.setattr(runtime, "_stop_locked", lambda: stopped.append(True))

    result = runtime.prompt("Retry me", timeout=60.0)
    assert result.status == "timeout"
    assert result.output == "Partial retry output"
    assert result.error == "Pi upstream stream stalled during retry"
    assert stopped == [True]


# ---------------------------------------------------------------------------
# P1-2 & P1-4 & P0-4 (Node integration): pi_host.mjs real Node verification
# ---------------------------------------------------------------------------


def test_pi_host_compaction_hook_thinking_persistence_and_turn_context_reset_in_node(
    tmp_path: Path,
) -> None:
    """Boot the real `syke/runtime/pi_host.mjs` under Node against a minimal Pi bundle stub
    and verify P1-2 (compaction args), P1-4 (thinking level across new_session/switch_session),
    and P0-4 (set_turn_context reset: true) live!
    """
    node_bin = _find_node_binary()
    host_dir = tmp_path / "host"
    bundle_dir = (
        host_dir / "node_modules" / "@earendil-works" / "pi-coding-agent" / "dist" / "bundle"
    )
    bundle_dir.mkdir(parents=True)

    shutil.copy2(PI_HOST_PATH, host_dir / "pi_host.mjs")
    (host_dir / "syke-tools.mjs").write_text(
        "export function createSykeToolsExtension() { return () => {}; }\n"
        "export function shutdownSykeTools() {}\n",
        encoding="utf-8",
    )

    # Create two synthetic session files: one with saved thinkingLevel='low', one without.
    resumed_with_thinking = tmp_path / "resumed-low.jsonl"
    resumed_with_thinking.write_text(
        json.dumps({"type": "thinking_level_change", "thinkingLevel": "low"}) + "\n",
        encoding="utf-8",
    )
    resumed_without_thinking = tmp_path / "resumed-none.jsonl"
    resumed_without_thinking.write_text(
        json.dumps({"type": "session", "version": 3}) + "\n",
        encoding="utf-8",
    )

    # Minimal stub bundle implementing Pi's exact exported symbols used by pi_host.mjs.
    (bundle_dir / "index.js").write_text(
        r"""
import fs from "node:fs";

const compactCalls = [];
let sessionCounter = 0;

function readBranch(filePath) {
  if (!filePath || !fs.existsSync(filePath)) return [];
  return fs.readFileSync(filePath, "utf8")
    .split("\n")
    .filter(Boolean)
    .map((line) => JSON.parse(line));
}

export function getAgentDir() {
  return process.cwd();
}

export const SettingsManager = {
  create: () => ({}),
};

export const SessionManager = {
  create: (cwd, sessionDir) => ({
    _file: `${sessionDir || cwd}/session-${++sessionCounter}.jsonl`,
    _branch: [],
    getSessionFile() { return this._file; },
    getBranch() { return this._branch; },
    getEntries() { return this._branch; },
    getLeafId() { return null; },
  }),
  open: (sessionPath) => ({
    _file: sessionPath,
    _branch: readBranch(sessionPath),
    getSessionFile() { return this._file; },
    getBranch() { return this._branch; },
    getEntries() { return this._branch; },
    getLeafId() { return null; },
  }),
};

export async function resolveCliModel({ cliProvider, cliModel }) {
  return { model: { provider: cliProvider || "openai", id: cliModel || "gpt-5.4" } };
}

export async function createAgentSessionServices({ resourceLoaderOptions }) {
  return {
    resourceLoaderOptions,
    modelRuntime: { getAvailableSnapshot: () => [] },
    diagnostics: [],
  };
}

export async function compact(...args) {
  compactCalls.push(args);
  return { summary: "compacted-ok", argsCount: args.length };
}

export async function createAgentSessionFromServices({
  services,
  sessionManager,
  model,
  thinkingLevel,
}) {
  const handlers = new Map();
  const pi = {
    on(name, fn) {
      if (!handlers.has(name)) handlers.set(name, []);
      handlers.get(name).push(fn);
    },
  };
  for (const factory of services.resourceLoaderOptions.extensionFactories || []) {
    factory(pi);
  }

  let currentThinking = thinkingLevel || "off";
  const subscribers = new Set();
  const session = {
    model: model || { provider: "openai", id: "gpt-5.4" },
    get thinkingLevel() { return currentThinking; },
    setThinkingLevel(level) { currentThinking = level; },
    isStreaming: false,
    isCompacting: false,
    steeringMode: "one-at-a-time",
    followUpMode: "one-at-a-time",
    sessionFile: sessionManager.getSessionFile(),
    sessionId: `sid-${sessionCounter}`,
    sessionName: undefined,
    autoCompactionEnabled: true,
    messages: [],
    pendingMessageCount: 0,
    sessionManager,
    agent: { waitForIdle: async () => {} },
    async bindExtensions() {},
    subscribe(fn) {
      subscribers.add(fn);
      return () => subscribers.delete(fn);
    },
    async prompt(message, opts) {
      opts?.preflightResult?.(true);
      const sysOpts = { customPrompt: undefined, sections: {} };
      for (const fn of handlers.get("before_agent_start") || []) {
        await fn({ systemPromptOptions: sysOpts }, {});
      }
      for (const fn of subscribers) {
        fn({ type: "test_prompt_observed", message, sysOpts });
        fn({ type: "agent_settled" });
      }
    },
    async compact(customInstructions) {
      const prep = { firstKeptEntryId: "e1", tokensBefore: 9999 };
      const sig = new AbortController().signal;
      let hookOut;
      for (const fn of handlers.get("session_before_compact") || []) {
        hookOut = await fn(
          { preparation: prep, signal: sig, customInstructions },
          {
            model: session.model,
            modelRegistry: {
              async getApiKeyAndHeaders(m) {
                if (customInstructions === "fail-auth") {
                  return { ok: false, error: "missing" };
                }
                return {
                  ok: true,
                  apiKey: `key-for-${m.id}`,
                  headers: { "x-syke-auth": "header-ok" },
                };
              },
            },
          },
        );
      }
      const lastCall = compactCalls[compactCalls.length - 1] || null;
      return {
        hookReturned: hookOut ?? null,
        compactCallCount: compactCalls.length,
        lastCallArgs: lastCall
          ? {
              hasPrep: lastCall[0] === prep,
              modelId: lastCall[1]?.id,
              apiKey: lastCall[2],
              headers: lastCall[3],
              hasCheckpointInstructions:
                typeof lastCall[4] === "string" &&
                lastCall[4].includes("## Active Space & Scope"),
              hasSignal: lastCall[5] === sig,
            }
          : null,
      };
    },
    getSessionStats() { return { assistantMessages: 1 }; },
    getLastAssistantText() { return ""; },
    dispose() {},
  };
  return { session };
}

export async function createAgentSessionRuntime(createRuntime, initial) {
  let current = await createRuntime(initial);
  const host = {
    get session() { return current.session; },
    async newSession() {
      const sm = SessionManager.create(initial.cwd, initial.cwd);
      current = await createRuntime({
        cwd: initial.cwd,
        agentDir: initial.agentDir,
        sessionManager: sm,
        sessionStartEvent: { type: "session_start", reason: "new" },
      });
      return { cancelled: false };
    },
    async switchSession(sessionPath) {
      const sm = SessionManager.open(sessionPath);
      current = await createRuntime({
        cwd: initial.cwd,
        agentDir: initial.agentDir,
        sessionManager: sm,
        sessionStartEvent: { type: "session_start", reason: "resume" },
      });
      return { cancelled: false };
    },
    async dispose() {},
  };
  return host;
}
""",
        encoding="utf-8",
    )

    commands = [
        # 1. Boot thinking level check
        {"id": "c1", "type": "get_state"},
        # 2. P1-4: Change thinking level to high, then new_session -> must stay high!
        {"id": "c2", "type": "set_thinking_level", "level": "high"},
        {"id": "c3", "type": "new_session"},
        {"id": "c4", "type": "get_state"},
        # 3. P1-4: switch_session to file with saved thinkingLevel='low' -> must keep 'low'!
        {"id": "c5", "type": "switch_session", "sessionPath": str(resumed_with_thinking)},
        {"id": "c6", "type": "get_state"},
        # 4. P1-4: switch_session to file WITHOUT saved thinkingLevel -> must apply active ('high')!
        {"id": "c7", "type": "switch_session", "sessionPath": str(resumed_without_thinking)},
        {"id": "c8", "type": "get_state"},
        # 5. P1-4: subsequent new_session STILL uses activeThinkingLevel ('high', never boot 'medium')!
        {"id": "c9", "type": "new_session"},
        {"id": "c10", "type": "get_state"},
        # 6. P1-2: session_before_compact hook invokes getApiKeyAndHeaders + 6-arg compact(...)!
        {"id": "c11", "type": "compact"},
        # 7. P1-2: failed auth falls back safely (returns undefined, does not invoke compact again).
        {"id": "c12", "type": "compact", "customInstructions": "fail-auth"},
        # 8. P0-4: set_turn_context with data, then reset=true with empty context clears prompt/sections!
        {
            "id": "c13",
            "type": "set_turn_context",
            "reset": True,
            "context": {
                "customPrompt": "Turn1Prompt",
                "sections": {"syke_memory": "SecretSpace1"},
                "spaceId": "work",
            },
        },
        {"id": "c14", "type": "prompt", "message": "hello-1"},
        {"id": "c15", "type": "set_turn_context", "reset": True, "context": {}},
        {"id": "c16", "type": "prompt", "message": "hello-2"},
    ]

    proc = subprocess.Popen(
        [
            str(node_bin),
            str(host_dir / "pi_host.mjs"),
            "--provider",
            "openai",
            "--model",
            "gpt-5.4",
            "--thinking",
            "medium",
            "--session-dir",
            str(tmp_path / "sessions"),
        ],
        cwd=str(tmp_path),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

    responses: dict[str, dict[str, Any]] = {}
    prompt_observations: list[dict[str, Any]] = []

    try:
        for cmd in commands:
            proc.stdin.write(json.dumps(cmd) + "\n")
            proc.stdin.flush()
            target_id = cmd["id"]
            settled = cmd["type"] != "prompt"
            got_resp = False
            deadline = time.monotonic() + 5.0
            while not (got_resp and settled):
                assert time.monotonic() < deadline, f"Timed out waiting for {target_id}"
                line = proc.stdout.readline()
                assert line, f"pi_host exited early: {proc.stderr.read()}"
                ev = json.loads(line)
                if ev.get("type") == "response" and ev.get("id") == target_id:
                    responses[target_id] = ev
                    got_resp = True
                elif ev.get("type") == "test_prompt_observed":
                    prompt_observations.append(ev)
                elif ev.get("type") == "agent_settled":
                    settled = True
        proc.stdin.close()
        proc.wait(timeout=5.0)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2.0)

    assert responses["c1"]["data"]["thinkingLevel"] == "medium"
    assert responses["c2"]["data"]["thinkingLevel"] == "high"
    assert responses["c4"]["data"]["thinkingLevel"] == "high"
    assert responses["c6"]["data"]["thinkingLevel"] == "low"
    assert responses["c8"]["data"]["thinkingLevel"] == "high"
    assert responses["c10"]["data"]["thinkingLevel"] == "high"

    # P1-2 assertions:
    c11 = responses["c11"]["data"]
    assert c11["hookReturned"] == {"compaction": {"summary": "compacted-ok", "argsCount": 6}}
    assert c11["compactCallCount"] == 1
    assert c11["lastCallArgs"] == {
        "hasPrep": True,
        "modelId": "gpt-5.4",
        "apiKey": "key-for-gpt-5.4",
        "headers": {"x-syke-auth": "header-ok"},
        "hasCheckpointInstructions": True,
        "hasSignal": True,
    }
    c12 = responses["c12"]["data"]
    assert c12["hookReturned"] is None
    assert c12["compactCallCount"] == 1

    # P0-4 assertions:
    assert len(prompt_observations) == 2
    assert prompt_observations[0]["message"] == "hello-1"
    assert prompt_observations[0]["sysOpts"]["customPrompt"] == "Turn1Prompt"
    assert prompt_observations[0]["sysOpts"]["sections"] == {"syke_memory": "SecretSpace1"}
    assert prompt_observations[1]["message"] == "hello-2"
    assert "customPrompt" not in prompt_observations[1]["sysOpts"]
    assert prompt_observations[1]["sysOpts"]["sections"] == {}

    # Also verify dead `getApiKey(` symbol is completely removed from pi_host.mjs.
    src = PI_HOST_PATH.read_text(encoding="utf-8")
    assert "modelRegistry?.getApiKey(" not in src
    assert "modelRegistry.getApiKey(" not in src
    assert "getApiKeyAndHeaders" in src


# ---------------------------------------------------------------------------
# P1-4 (Python client): pi_client syncs _active_thinking_level after switch/new
# ---------------------------------------------------------------------------


def test_pi_client_syncs_active_thinking_level_after_switch_and_new_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = _make_runtime(tmp_path, monkeypatch, thinking_level="high")
    runtime._process = SimpleNamespace(poll=lambda: None)  # type: ignore[assignment]
    runtime._stream = _SimpleStream()  # type: ignore[assignment]
    runtime._active_thinking_level = "high"

    session_file = tmp_path / "control" / "sessions" / "old-thread.jsonl"
    session_file.parent.mkdir(parents=True, exist_ok=True)
    session_file.write_text('{"type":"session","version":3}\n', encoding="utf-8")

    thinking_calls: list[str] = []
    monkeypatch.setattr(runtime, "_send", lambda _payload: None)
    monkeypatch.setattr(runtime, "get_session_stats", lambda timeout=10.0: {})
    monkeypatch.setattr(runtime, "get_session_stats", lambda timeout=10.0: {"assistantMessages": 1})
    monkeypatch.setattr(runtime, "switch_session", lambda _p, timeout=15.0: {"cancelled": False})
    monkeypatch.setattr(runtime, "new_session", lambda timeout=30.0: {"cancelled": False})
    monkeypatch.setattr(
        runtime,
        "set_thinking_level",
        lambda level, timeout=10.0: (
            thinking_calls.append(level)
            or setattr(runtime, "_active_thinking_level", level)
            or {"thinkingLevel": level}
        ),
    )

    # Case A: switch_session loads a session whose saved thinkingLevel is 'low'.
    # Even though runtime._active_thinking_level was 'high' beforehand, get_state() syncs
    # it to 'low', forcing set_thinking_level('high') to be called!
    monkeypatch.setattr(
        runtime,
        "get_state",
        lambda timeout=10.0: {"sessionFile": str(session_file), "thinkingLevel": "low"},
    )
    res_switch = runtime.prompt(
        "Resume thread",
        session_file=session_file,
        thinking_level="high",
        restore_thinking=False,
        timeout=5.0,
    )
    assert res_switch.ok
    assert thinking_calls == ["high"]
    assert runtime._active_thinking_level == "high"

    # Case B: new_session reports 'medium' from get_state() -> must re-apply 'high'!
    thinking_calls.clear()
    monkeypatch.setattr(
        runtime,
        "get_state",
        lambda timeout=10.0: {
            "sessionFile": str(tmp_path / "new.jsonl"),
            "thinkingLevel": "medium",
        },
    )
    res_new = runtime.prompt(
        "Fresh turn",
        new_session=True,
        thinking_level="high",
        restore_thinking=False,
        timeout=5.0,
    )
    assert res_new.ok
    assert thinking_calls == ["high"]
    assert runtime._active_thinking_level == "high"


# ---------------------------------------------------------------------------
# P1-5: pi_ask forwards selected_sources to build_foreground_turn_bundle
# ---------------------------------------------------------------------------


def test_pi_ask_forwards_selected_sources_to_foreground_turn_bundle(
    db,
    user_id: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_root = tmp_path / "workspace"
    session_dir = tmp_path / "control" / "sessions"
    workspace_root.mkdir(parents=True)
    session_dir.mkdir(parents=True)

    captured_kwargs: dict[str, Any] = {}

    def _fake_bundle(*_args: Any, **kwargs: Any) -> dict[str, Any]:
        captured_kwargs.update(kwargs)
        return {
            "custom_prompt": "syke-self",
            "sections": {"syke_memory": "memex"},
            "user_message": "question",
        }

    class _FakeRuntime:
        is_alive = True
        _bundled_host_active = True

        def set_turn_context(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
            return {"applied": True}

        def prompt(self, *_args: Any, **_kwargs: Any) -> PiCycleResult:
            return _ok_cycle_result()

    monkeypatch.setattr(workspace_module, "WORKSPACE_ROOT", workspace_root)
    monkeypatch.setattr(workspace_module, "SESSIONS_DIR", session_dir)
    monkeypatch.setattr("syke.runtime.start_pi_runtime", lambda **_kwargs: _FakeRuntime())
    monkeypatch.setattr(
        "syke.runtime.prompt_context.build_foreground_turn_bundle",
        _fake_bundle,
    )
    monkeypatch.setattr(
        pi_ask_module,
        "get_selected_sources",
        lambda _uid: ("codex", "claude-desktop"),
    )

    answer, meta = pi_ask_module.pi_ask(
        db,
        user_id,
        "What did I work on?",
        interactive_thread=True,
        use_pool=False,
        timeout=10.0,
    )
    assert answer == "done"
    assert meta["error"] is None
    assert captured_kwargs["selected_sources"] == ("codex", "claude-desktop")


# ---------------------------------------------------------------------------
# Seam #5: PiRuntime.start() kills orphan process if startup readiness fails
# ---------------------------------------------------------------------------


def test_pi_runtime_start_kills_orphan_process_on_startup_ready_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace_root = tmp_path / "workspace"
    session_dir = tmp_path / "control" / "sessions"
    workspace_root.mkdir(parents=True)
    session_dir.mkdir(parents=True)

    runtime = _make_runtime(tmp_path, monkeypatch)

    class _OrphanCandidateProcess:
        def __init__(self) -> None:
            self.pid = 919191
            self.stdin = io.BytesIO()
            self.stdout = io.BytesIO(b"")
            self.stderr = io.BytesIO(b"startup probe boom\n")
            self._rc: int | None = None
            self.terminated = False

        def poll(self) -> int | None:
            return self._rc

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            if self._rc is None:
                raise subprocess.TimeoutExpired(cmd="node", timeout=0.2)
            return self._rc

        def terminate(self) -> None:
            self.terminated = True
            self._rc = -15

        def kill(self) -> None:
            self._rc = -9

    fake_proc = _OrphanCandidateProcess()

    monkeypatch.setattr(pi_client._pi_catalog, "_prepare_host_oauth_for_runtime", lambda _p: None)
    monkeypatch.setattr(
        pi_client,
        "configure_pi_workspace",
        lambda _ws, session_dir=None: {},
    )
    monkeypatch.setattr(pi_client, "launch_skill_paths", lambda _ws: [])
    monkeypatch.setattr(pi_client, "record_launch_identity", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        pi_client,
        "_build_rpc_launch_command",
        lambda **_kwargs: (["/usr/bin/node", "/tmp/pi_host.mjs"], {}),
    )
    monkeypatch.setattr(
        pi_client._pi_catalog,
        "_build_pi_process_env",
        lambda env, provider=None: dict(env),
    )
    monkeypatch.setattr("syke.runtime.sandbox.is_sandbox_disabled", lambda: True)
    monkeypatch.setattr(pi_client.subprocess, "Popen", lambda *_a, **_kw: fake_proc)
    monkeypatch.setattr(
        runtime,
        "_wait_for_startup_ready",
        lambda timeout=2.0: (_ for _ in ()).throw(
            RuntimeError("Pi failed to start: probe rejected")
        ),
    )

    with pytest.raises(RuntimeError, match="probe rejected"):
        runtime.start()

    assert fake_proc.terminated is True
    assert runtime._process is None
    assert runtime.is_alive is False
    assert runtime._bundled_host_active is False


# ---------------------------------------------------------------------------
# Claude Desktop Adapter: adapter-claude-desktop.md LevelDB WAL + Blink Snappy docs
# ---------------------------------------------------------------------------


def test_claude_desktop_adapter_documents_leveldb_wal_and_blink_snappy_framing() -> None:
    seed_path = get_seed_adapter_md_path("claude-desktop")
    assert seed_path is not None and seed_path.is_file()
    content = seed_path.read_text(encoding="utf-8")

    for required in (
        "32 KiB",
        "32,768",
        "<IHB",
        "<QI",
        r"\xff\x11\x02",
        "val[:8]",
        "StructuredClone",
        "snappy_uncompressed_length",
        "snappy_uncompress",
        "libsnappy",
        "$TMPDIR",
        "No separate local durable memory surface is confirmed.",
    ):
        assert required in content, (
            f"Missing expected marker in adapter-claude-desktop.md: {required!r}"
        )

    # Must stay 100% portable / OSS-neutral (no personal home paths).
    assert "/Users/" not in content
    assert "/home/" not in content
    assert "C:\\Users\\" not in content


# ---------------------------------------------------------------------------
# Live P0 Regression: Settled Stop/abort must NOT poison warm pool slot
# ---------------------------------------------------------------------------


def test_settled_abort_on_warm_pooled_runtime_does_not_poison_next_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Aborting a turn when clear_queue+abort settles cleanly must reset `_stream`
    so the very next prompt acquired from the warm pool completes normally instead
    of immediately returning `status="canceled"`.
    """
    runtime = _make_runtime(tmp_path, monkeypatch)

    class _AbortThenCompleteStream(_SimpleStream):
        def __init__(self) -> None:
            super().__init__(output="second-turn-ok")
            self.wait_calls = 0

        def wait(self, timeout: float | None = None, **_kwargs: Any) -> bool:
            del timeout
            self.wait_calls += 1
            if self.wait_calls == 1:
                self.aborted = True
                self.error = "canceled"
                return True
            return True

        def reset(self) -> None:
            super().reset()
            self.aborted = False
            self.error = None

        def wait_settled_after_abort(self, timeout: float = 0.75) -> bool:
            del timeout
            return True

    stream = _AbortThenCompleteStream()
    runtime._process = SimpleNamespace(poll=lambda: None)  # type: ignore[assignment]
    runtime._stream = stream  # type: ignore[assignment]
    monkeypatch.setattr(runtime, "_send", lambda _payload: None)
    monkeypatch.setattr(runtime, "get_session_stats", lambda timeout=10.0: {})

    pool = SykeRuntimePools().foreground
    monkeypatch.setattr("syke.runtime.pool.PiRuntime", lambda **_kw: runtime)
    monkeypatch.setattr(
        "syke.runtime.pool.resolve_pi_launch_binding",
        lambda _model=None: SimpleNamespace(
            provider="openai", model="gpt-5.4", thinking_level="high"
        ),
    )
    monkeypatch.setattr(runtime, "start", lambda **_kw: None)

    ws = tmp_path / "ws"
    sessions = tmp_path / "sessions"

    # Turn 1: mid-flight Stop/abort settles cleanly -> slot stays alive & returns to pool.
    with pool.acquire(workspace_dir=ws, session_dir=sessions, affinity_key="thr_aborted") as lease1:
        res1 = lease1.runtime.prompt("Long running query", timeout=30.0)
        assert res1.status == "canceled"
        assert lease1.runtime.is_alive is True
        assert stream.aborted is False

    # Turn 2: fresh thread reuses the exact same warm slot -> MUST complete cleanly!
    with pool.acquire(workspace_dir=ws, session_dir=sessions, affinity_key="thr_fresh") as lease2:
        assert lease2.runtime is runtime
        res2 = lease2.runtime.prompt("Follow-up on fresh thread", timeout=30.0)
        assert res2.status == "completed"
        assert res2.output == "second-turn-ok"

    # Belt-and-suspenders: even if `_stream.aborted` was somehow left True before
    # `prompt()` entry (without `cancel_event` set), `prompt()` clears it and runs cleanly.
    stream.aborted = True
    stream.error = "stale"
    res3 = runtime.prompt("Third turn after stale flag", timeout=30.0)
    assert res3.status == "completed"
    assert res3.output == "second-turn-ok"
