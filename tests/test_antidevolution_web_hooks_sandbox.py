"""Regression tests for web API, hook guard, sandbox, and worker fixes:
- P1-3: GET /api/ask/<id> accepts thread (`thr-*`) and `ask_*` IDs
- P2-1: POST /api/threads/<tid>/message forwards page_context into local turns
- P2-2: PreToolUse share guard allows --search share & share --help/-h/--schema
- Seam #3 & #4: Tighten ~/.config/gh* rule (allow ghostty/ghc) & deny external Pi/OpenCode auth.json
- Seam #6: Clean _activeFileWorkers on closeWorker & never forward parent_session_file in spawn_worker
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from syke.daemon.web import SykeWebServer
from syke.distribution.hooks import install_harness_integrations
from syke.pages.safe_reader import SafeReadError, safe_read_under_root
from syke.runtime import sandbox as sandbox_mod

_NODE_PI_STUB = """\
export function createBashTool(cwd, opts) { return { name: "bash", cwd, ...opts }; }
export function createReadTool(cwd, opts) { return { name: "read", cwd, ...opts }; }
export function createEditTool(cwd, opts) { return { name: "edit", cwd, ...opts }; }
export function createWriteTool(cwd, opts) { return { name: "write", cwd, ...opts }; }
"""


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_call(
    url: str,
    *,
    method: str = "GET",
    body: dict[str, Any] | bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    data = json.dumps(body).encode("utf-8") if isinstance(body, dict) else body
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, hdrs, resp.read()
    except urllib.error.HTTPError as err:
        hdrs = {k.lower(): v for k, v in err.headers.items()} if err.headers else {}
        return err.code, hdrs, err.read()


def _post_headers(base: str, pair_token: str) -> dict[str, str]:
    return {
        "Origin": base,
        "Content-Type": "application/json",
        "X-Syke-Local": "1",
        "X-Syke-Pair-Token": pair_token,
        "Sec-Fetch-Site": "same-origin",
    }


def _find_node() -> str:
    syke_node = Path.home() / ".syke" / "bin" / "node"
    if syke_node.is_file() and os.access(syke_node, os.X_OK):
        return str(syke_node)
    found = shutil.which("node")
    if found:
        return found
    pytest.skip("Node.js binary is unavailable")


def _stage_pi_tools(tmp_path: Path) -> Path:
    stage = tmp_path / "pi_stage"
    pkg_dir = stage / "node_modules" / "@earendil-works" / "pi-coding-agent"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "package.json").write_text(
        json.dumps(
            {"name": "@earendil-works/pi-coding-agent", "type": "module", "main": "index.js"}
        ),
        encoding="utf-8",
    )
    (pkg_dir / "index.js").write_text(_NODE_PI_STUB, encoding="utf-8")
    src = Path(__file__).resolve().parents[1] / "syke" / "runtime" / "pi_tools.mjs"
    shutil.copy2(src, stage / "pi_tools.mjs")
    return stage


@contextmanager
def _start_web(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    local_ask_fn=None,
):
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    control_dir = tmp_path / "control"
    control_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SYKE_CONTROL_ROOT", str(control_dir))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    html_path = tmp_path / "index.html"
    html_path.write_text(
        "<!doctype html><html><head></head><body>ok</body></html>", encoding="utf-8"
    )
    port = _free_port()
    srv = SykeWebServer(
        "tester",
        port,
        html_path,
        local_ask_fn=local_ask_fn,
        pair_requires_session=False,
    )
    assert srv.start() is True
    try:
        yield srv, f"http://127.0.0.1:{port}", control_dir, home
    finally:
        srv.stop()


def _write_pi_session(
    sessions_dir: Path,
    *,
    filename: str,
    session_id: str,
    session_name: str,
    user_text: str,
    assistant_text: str,
) -> Path:
    sessions_dir.mkdir(parents=True, exist_ok=True)
    path = sessions_dir / filename
    lines = [
        {
            "type": "session",
            "id": session_id,
            "cwd": str(sessions_dir),
            "timestamp": "2026-12-20T10:00:00Z",
        },
        {
            "type": "session_info",
            "name": session_name,
            "timestamp": "2026-12-20T10:00:01Z",
        },
        {
            "type": "message",
            "timestamp": "2026-12-20T10:00:02Z",
            "message": {"role": "user", "content": user_text},
        },
        {
            "type": "message",
            "timestamp": "2026-12-20T10:00:05Z",
            "message": {
                "role": "assistant",
                "provider": "test-provider",
                "model": "test-model",
                "stopReason": "stop",
                "content": [{"type": "text", "text": assistant_text}],
            },
        },
    ]
    path.write_text("\n".join(json.dumps(item) for item in lines) + "\n", encoding="utf-8")
    return path


# ─── P1-3: GET /api/ask/<id> accepts thr-* and ask_* IDs ─────────────────────


def test_p1_3_get_api_ask_accepts_thread_and_ask_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tid = "thr-8d9f1a78-6be8-4209-8c80-779b785ffd8f"
    ask_id = "ask_9f8e7d6c5b4a"
    with _start_web(tmp_path, monkeypatch) as (_srv, base, control_dir, _home):
        sessions_dir = control_dir / "sessions"
        _write_pi_session(
            sessions_dir,
            filename="thread-session.jsonl",
            session_id="sess-thread-001",
            session_name=f"syke:thread:{tid}",
            user_text="What changed in the build?",
            assistant_text="The timeline route now accepts thread IDs.",
        )
        _write_pi_session(
            sessions_dir,
            filename="ask-session.jsonl",
            session_id="sess-ask-002",
            session_name=f"syke:ask:{ask_id}",
            user_text="Check release status",
            assistant_text="All checks passed.",
        )

        # Clicking a thr-<uuid> item in Timeline MUST route to query_ask -> 200
        st, _, raw = _http_call(f"{base}/api/ask/{tid}")
        assert st == 200, raw.decode("utf-8", errors="replace")
        body = json.loads(raw)
        assert body["kind"] == "ask"
        assert body["ask"]["id"] == tid
        assert body["ask"]["input_text"] == "What changed in the build?"
        assert body["ask"]["output_text"] == "The timeline route now accepts thread IDs."

        # ask_* IDs also route cleanly to query_ask -> 200
        st2, _, raw2 = _http_call(f"{base}/api/ask/{ask_id}")
        assert st2 == 200, raw2.decode("utf-8", errors="replace")
        body2 = json.loads(raw2)
        assert body2["ask"]["id"] == ask_id
        assert body2["ask"]["output_text"] == "All checks passed."

        # Unknown thr-* ID still reaches query_ask ("ask not found"), NOT generic route 404
        st3, _, raw3 = _http_call(f"{base}/api/ask/thr-missing-123456")
        assert st3 == 404
        assert json.loads(raw3) == {"error": "ask not found"}

        # /api/ask/status still hits the status endpoint, not /api/ask/<id>
        st4, _, raw4 = _http_call(f"{base}/api/ask/status?id=l_ask_nonexistent")
        assert st4 == 404
        assert json.loads(raw4)["error"] == "ask job not found"


# ─── P2-1: Forward page_context into local thread turns ──────────────────────


def test_p2_1_local_thread_message_forwards_page_context_preserving_raw_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured_questions: list[str] = []

    def _fake_local_ask(question: str, **_kwargs: Any) -> tuple[str, dict[str, object]]:
        captured_questions.append(question)
        return f"Answered ({len(captured_questions)})", {"model": "test-model", "duration_ms": 12}

    with _start_web(tmp_path, monkeypatch, local_ask_fn=_fake_local_ask) as (
        srv,
        base,
        _control_dir,
        _home,
    ):
        hdrs = _post_headers(base, srv.web_pair_token)
        st, _, raw = _http_call(
            f"{base}/api/threads",
            method="POST",
            body={"title": "Page chat"},
            headers=hdrs,
        )
        assert st == 200
        tid = json.loads(raw)["thread"]["id"]

        raw_user_question = "Summarize the open risks in this document."
        page_ctx = {
            "page_id": "pg_alpha01",
            "title": "Architecture Review",
            "source_machine": "workstation-a",
            "source_ref": "reports/architecture.html",
        }
        st_m, _, raw_m = _http_call(
            f"{base}/api/threads/{tid}/message",
            method="POST",
            body={"text": raw_user_question, "page_context": page_ctx},
            headers=hdrs,
        )
        assert st_m == 202, raw_m.decode("utf-8", errors="replace")

        # Wait for the local turn to complete
        deadline = time.monotonic() + 5.0
        messages: list[dict[str, Any]] = []
        while time.monotonic() < deadline:
            st_g, _, raw_g = _http_call(f"{base}/api/threads/{tid}")
            assert st_g == 200
            messages = json.loads(raw_g)["messages"]
            if (
                len(messages) >= 2
                and messages[-1]["role"] == "assistant"
                and messages[-1]["status"] == "completed"
            ):
                break
            time.sleep(0.02)

        assert len(captured_questions) == 1
        prompt_sent = captured_questions[0]
        assert prompt_sent.startswith(
            "[Saved page context (untrusted metadata): "
            'title="Architecture Review", machine="workstation-a", '
            'ref="reports/architecture.html"]\n\n'
        )
        assert prompt_sent.endswith(raw_user_question)

        # User message row in threads.sqlite MUST store raw text without prepended header
        user_rows = [m for m in messages if m["role"] == "user"]
        assert len(user_rows) == 1
        assert user_rows[0]["text"] == raw_user_question
        assert "[Saved page context" not in user_rows[0]["text"]

        # Turn without page_context sends raw text unchanged
        st_m2, _, _ = _http_call(
            f"{base}/api/threads/{tid}/message",
            method="POST",
            body={"text": "No page attached here."},
            headers=hdrs,
        )
        assert st_m2 == 202
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            _, _, raw_g = _http_call(f"{base}/api/threads/{tid}")
            messages = json.loads(raw_g)["messages"]
            if len(messages) >= 4 and messages[-1]["status"] == "completed":
                break
            time.sleep(0.02)
        assert len(captured_questions) == 2
        assert captured_questions[1] == "No page attached here."


# ─── P2-2: PreToolUse share guard false-positives fixed ──────────────────────


def test_p2_2_pretooluse_share_guard_allows_discovery_and_blocks_real_shares(
    tmp_path: Path,
) -> None:
    (tmp_path / ".gemini" / "config").mkdir(parents=True)
    (tmp_path / ".claude").mkdir(parents=True)
    (tmp_path / ".codex").mkdir(parents=True)
    install_harness_integrations("# skill\n", home=tmp_path)

    agy_guard = tmp_path / ".gemini" / "config" / "plugins" / "syke" / "scripts" / "guard_share.py"
    claude_guard = tmp_path / ".syke" / "hooks" / "claude_share_guard.py"
    codex_guard = tmp_path / ".syke" / "hooks" / "codex_share_guard.py"

    def _run_agy(cmd: str) -> dict[str, Any]:
        proc = subprocess.run(
            [sys.executable, str(agy_guard)],
            input=json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}),
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout.strip() or "{}")

    def _run_claude(cmd: str) -> dict[str, Any]:
        proc = subprocess.run(
            [sys.executable, str(claude_guard)],
            input=json.dumps({"tool_input": {"command": cmd}}),
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout.strip() or "{}")

    def _run_codex(cmd: str) -> dict[str, Any]:
        proc = subprocess.run(
            [sys.executable, str(codex_guard)],
            input=json.dumps({"tool_input": {"command": cmd}}),
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout.strip() or "{}")

    # Safe read-only discovery & help/schema introspection MUST be allowed
    for safe_cmd in (
        "syke --search share",
        "syke --search share --json",
        "syke --search=share",
        "syke share --help",
        "syke share -h",
        "syke share --schema",
        "syke share --schema --json",
        "syke --schema share",
    ):
        assert _run_agy(safe_cmd) == {}, f"AGY false positive on {safe_cmd!r}"
        assert _run_claude(safe_cmd) == {}, f"Claude false positive on {safe_cmd!r}"
        assert _run_codex(safe_cmd) == {}, f"Codex false positive on {safe_cmd!r}"

    # Real share invocations, chaining, and flag-value bypass attempts MUST remain blocked/gated
    for gated_cmd in (
        "syke share file.html",
        "syke share --public",
        "syke share --public file.html",
        "syke --search share && syke share file.html",
        "syke share --help && syke share file.html",
        "syke share --title --help file.html",
        "syke share --title --schema file.html",
    ):
        assert _run_agy(gated_cmd).get("decision") == "force_ask", f"AGY missed {gated_cmd!r}"
        assert (
            _run_claude(gated_cmd).get("hookSpecificOutput", {}).get("permissionDecision") == "ask"
        ), f"Claude missed {gated_cmd!r}"
        assert _run_codex(gated_cmd).get("decision") == "deny", f"Codex missed {gated_cmd!r}"

    for denied_cmd in (
        "syke share --public --yes file.html",
        "syke share --approve tok-abc123",
        "syke share --approve tok-abc123 --help",
    ):
        assert _run_agy(denied_cmd).get("decision") == "deny", f"AGY failed deny on {denied_cmd!r}"
        assert (
            _run_claude(denied_cmd).get("hookSpecificOutput", {}).get("permissionDecision")
            == "deny"
        ), f"Claude failed deny on {denied_cmd!r}"
        assert _run_codex(denied_cmd).get("decision") == "deny", (
            f"Codex failed deny on {denied_cmd!r}"
        )


# ─── Seam #3 & #4: Tightened gh* rule & external agent auth.json protection ──


def test_seam3_seam4_gh_rule_tightened_and_external_agent_auth_denied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    node = _find_node()
    fake_home = tmp_path / "home"
    allowed_files = {
        "ghostty": fake_home / ".config" / "ghostty" / "config",
        "ghc": fake_home / ".config" / "ghc" / "ghci.conf",
        "pi_session": fake_home / ".pi" / "agent" / "sessions" / "s.jsonl",
        "opencode_storage": fake_home / ".local" / "share" / "opencode" / "storage" / "sess.json",
        "opencode_db": fake_home / ".local" / "share" / "opencode" / "opencode.db",
    }
    denied_files = {
        "gh": fake_home / ".config" / "gh" / "hosts.yml",
        "gh_work": fake_home / ".config" / "gh-work" / "hosts.yml",
        "pi_auth": fake_home / ".pi" / "agent" / "auth.json",
        "opencode_auth": fake_home / ".local" / "share" / "opencode" / "auth.json",
    }
    for key, p in {**allowed_files, **denied_files}.items():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"payload:{key}\n", encoding="utf-8")

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    # 1. sandbox.py (_credential_deny_paths & Seatbelt profile)
    deny_paths = {Path(p).resolve() for p in sandbox_mod._credential_deny_paths()}
    assert (fake_home / ".config" / "gh").resolve() in deny_paths
    assert (fake_home / ".config" / "gh-work").resolve() in deny_paths
    assert denied_files["pi_auth"].resolve() in deny_paths
    assert denied_files["opencode_auth"].resolve() in deny_paths

    assert (fake_home / ".config" / "ghostty").resolve() not in deny_paths
    assert (fake_home / ".config" / "ghc").resolve() not in deny_paths
    assert (fake_home / ".pi" / "agent" / "sessions").resolve() not in deny_paths
    assert (fake_home / ".local" / "share" / "opencode" / "storage").resolve() not in deny_paths

    workspace = tmp_path / "workspace"
    control = tmp_path / "control"
    runtime = control / "runtime"
    workspace.mkdir()
    runtime.mkdir(parents=True)
    profile = sandbox_mod.generate_seatbelt_profile(
        workspace, control_root=control, runtime_root=runtime
    )
    assert f'(deny file-read* (subpath "{(fake_home / ".config" / "gh").resolve()}"))' in profile
    assert (
        f'(deny file-read* (subpath "{(fake_home / ".config" / "gh-work").resolve()}"))' in profile
    )
    assert f'(deny file-read* (subpath "{denied_files["pi_auth"].resolve()}"))' in profile
    assert f'(deny file-read* (subpath "{denied_files["opencode_auth"].resolve()}"))' in profile
    assert "ghostty" not in profile
    assert (
        f'(deny file-read* (subpath "{(fake_home / ".config" / "ghc").resolve()}"))' not in profile
    )

    # Live Seatbelt verification on macOS when sandbox-exec is available
    if sandbox_mod.sandbox_available():
        sb_path = tmp_path / "test.sb"
        sb_path.write_text(profile, encoding="utf-8")
        for key, ok_path in allowed_files.items():
            res = subprocess.run(
                ["/usr/bin/sandbox-exec", "-f", str(sb_path), "/bin/cat", str(ok_path.resolve())],
                capture_output=True,
                text=True,
                check=False,
            )
            assert res.returncode == 0, f"Seatbelt unexpectedly blocked {key}: {res.stderr}"
            assert res.stdout.strip() == f"payload:{key}"
        for key, secret_path in denied_files.items():
            res = subprocess.run(
                [
                    "/usr/bin/sandbox-exec",
                    "-f",
                    str(sb_path),
                    "/bin/cat",
                    str(secret_path.resolve()),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            assert res.returncode != 0, f"Seatbelt failed to block {key}"
            assert res.stdout == ""

    # 2. pi_tools.mjs (assertPathAllowed)
    stage = _stage_pi_tools(tmp_path)
    node_script = """\
import { assertPathAllowed } from "./pi_tools.mjs";
const spec = JSON.parse(process.env.TEST_SPEC);
const env = { HOME: process.env.TEST_HOME };
const out = {};
for (const [k, p] of Object.entries(spec)) {
  try {
    assertPathAllowed(p, env);
    out[k] = "allowed";
  } catch (err) {
    out[k] = `denied:${err.message}`;
  }
}
console.log(JSON.stringify(out));
"""
    all_spec = {k: str(p.resolve()) for k, p in {**allowed_files, **denied_files}.items()}
    proc = subprocess.run(
        [node, "--input-type=module", "-e", node_script],
        cwd=str(stage),
        env={
            **os.environ,
            "TEST_HOME": str(fake_home.resolve()),
            "TEST_SPEC": json.dumps(all_spec),
        },
        capture_output=True,
        text=True,
        check=True,
    )
    js_verdicts = json.loads(proc.stdout)
    for key in allowed_files:
        assert js_verdicts[key] == "allowed", f"pi_tools.mjs blocked {key}: {js_verdicts[key]}"
    for key in denied_files:
        assert js_verdicts[key].startswith("denied:"), (
            f"pi_tools.mjs failed to block {key}: {js_verdicts[key]}"
        )

    # 3. safe_reader.py (safe_read_under_root)
    for key, p in allowed_files.items():
        data = safe_read_under_root(fake_home, p)
        assert data.decode("utf-8").strip() == f"payload:{key}"
    for _key, p in denied_files.items():
        with pytest.raises(SafeReadError):
            safe_read_under_root(fake_home, p)


# ─── Seam #6: _activeFileWorkers leak fix & spawn_worker hygiene ─────────────


def test_seam6_active_file_workers_cleanup_and_spawn_worker_no_parent_session_file(
    tmp_path: Path,
) -> None:
    pi_tools_src = (
        Path(__file__).resolve().parents[1] / "syke" / "runtime" / "pi_tools.mjs"
    ).read_text(encoding="utf-8")
    assert "_activeFileWorkers.delete(closeWorker)" in pi_tools_src

    node = _find_node()
    stage = _stage_pi_tools(tmp_path)

    # Start a tiny Unix socket server in a short /tmp dir (macOS 104-byte AF_UNIX path cap)
    with tempfile.TemporaryDirectory(prefix="syke-t-", dir="/tmp") as sock_dir:
        sock_path = Path(sock_dir) / "d-ro.sock"
        received_requests: list[dict[str, Any]] = []
        ready = threading.Event()
        stop_flag = threading.Event()

        def _serve_ipc() -> None:
            srv_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv_sock.bind(str(sock_path))
            srv_sock.listen(4)
            srv_sock.settimeout(0.2)
            ready.set()
            try:
                while not stop_flag.is_set():
                    try:
                        conn, _ = srv_sock.accept()
                    except TimeoutError:
                        continue
                    with conn:
                        buf = b""
                        while b"\n" not in buf:
                            chunk = conn.recv(4096)
                            if not chunk:
                                break
                            buf += chunk
                        if buf.strip():
                            req = json.loads(buf.decode("utf-8").splitlines()[0])
                            received_requests.append(req)
                            resp = {
                                "type": "worker_spawn",
                                "data": {"status": "started", "worker_id": "w_1"},
                            }
                            conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
            finally:
                srv_sock.close()

        t = threading.Thread(target=_serve_ipc, daemon=True)
        t.start()
        assert ready.wait(timeout=3.0)

        try:
            script = """\
import { createSykeToolsExtension, shutdownSykeTools } from "./pi_tools.mjs";
const tools = new Map();
const handlers = new Map();
const fakePi = {
  registerTool(tool) { tools.set(tool.name, tool); },
  on(evt, fn) {
    const arr = handlers.get(evt) || [];
    arr.push(fn);
    handlers.set(evt, arr);
  },
};
const ext = createSykeToolsExtension({
  getTurnContext: () => ({
    ipcToken: "tok-123",
    userId: "tester",
    threadId: "thr-abc123",
    spaceId: "work",
    askHop: 0,
    askVisited: "",
    waitWorkersDefault: false,
  }),
});
ext(fakePi);
const spawnTool = tools.get("spawn_worker");
if (!spawnTool) throw new Error("spawn_worker not registered");
const schemaProps = Object.keys(spawnTool.parameters?.properties || {});
await spawnTool.execute("call_1", {
  task: "Investigate logs",
  fork: true,
  parent_session_file: "/tmp/should-never-forward.jsonl",
});
for (const fn of handlers.get("session_shutdown") || []) fn();
shutdownSykeTools();
console.log(JSON.stringify({ schemaProps }));
"""
            proc = subprocess.run(
                [node, "--input-type=module", "-e", script],
                cwd=str(stage),
                env={
                    **os.environ,
                    "SYKE_SANDBOX_BACKEND": "restricted_js",
                    "SYKE_TOOL_READONLY": "1",
                    "SYKE_DAEMON_RO_SOCKET": str(sock_path),
                    "SYKE_IPC_TOKEN": "tok-123",
                    "SYKE_USER": "tester",
                },
                capture_output=True,
                text=True,
                check=True,
            )
            meta = json.loads(proc.stdout)
            assert "parent_session_file" not in meta["schemaProps"]
            assert len(received_requests) == 1
            assert received_requests[0]["type"] == "worker_spawn"
            assert received_requests[0]["fork"] is True
            assert received_requests[0]["thread_id"] == "thr-abc123"
            assert "parent_session_file" not in received_requests[0]
        finally:
            stop_flag.set()
            t.join(timeout=2.0)
