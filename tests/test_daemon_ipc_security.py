"""Consolidated security & real-invariant tests for daemon IPC, workers, and own-device parity."""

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
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from syke.daemon import ipc as ipc_mod
from syke.daemon.ask_workers import DaemonAskWorkerError, DaemonAskWorkerSupervisor
from syke.daemon.daemon import SykeDaemon
from syke.daemon.ipc import (
    AMBIENT_SANDBOX_SCOPES,
    IPC_MAX_REQUEST_BYTES,
    IPC_PROTOCOL_VERSION,
    OWN_DEVICE_REMOTE_SCOPES,
    REMOTE_READONLY_SCOPES,
    DaemonIpcRemoteError,
    DaemonIpcServer,
    DaemonIpcUnavailable,
    ScopedIpcRegistry,
    _send_scoped_ipc_request,
    ask_via_daemon,
    daemon_page_remove,
    daemon_page_save,
    daemon_peer_ask,
    daemon_peer_list,
    daemon_record_admit,
    ro_socket_path_for_user,
    set_active_scoped_registry,
    socket_path_for_user,
)
from syke.llm.backends import AskEvent
from syke.net import sync as sync_mod
from syke.net.devices import (
    is_own_device_peer,
    load_devices_state,
    load_or_create_device_identity,
    own_device_peer_pubkeys,
    register_paired_peer,
    save_devices_state,
)
from syke.net.protocol import ValidatedEnvelope
from syke.runtime import pool as pool_mod
from syke.runtime import workspace as ws_mod
from syke.runtime.threads import ThreadManager
from syke.runtime.workers import WorkerManager, WorkerRecord
from syke.spaces import add_space

REPO_ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def _short_sock_dir(prefix: str = "syke-ipc-"):
    """Short Unix socket directory under /tmp (macOS 104-byte sun_path limit)."""
    d = Path("/tmp") / f"{prefix}{os.getpid()}-{os.urandom(3).hex()}"
    d.mkdir(mode=0o700, exist_ok=True)
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _require_unix_socket() -> None:
    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("Unix domain sockets unavailable")
    with _short_sock_dir("syke-probe-") as d:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.bind(str(d / "p.sock"))
        except OSError:
            pytest.skip("Unix domain socket bind not permitted")
        finally:
            s.close()


def _raw_ipc(sock_path: Path, **fields: Any) -> dict[str, Any]:
    payload = {"protocol": IPC_PROTOCOL_VERSION, "user_id": "alice", **fields}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(5.0)
        s.connect(str(sock_path))
        s.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        with s.makefile("r", encoding="utf-8") as r:
            return json.loads(r.readline())


def _find_node_and_stub_modules(tmp_path: Path) -> tuple[Path, Path]:
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js runtime not found")
    pkg = tmp_path / "stub_nm" / "@earendil-works" / "pi-coding-agent" / "dist" / "bundle"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "index.js").write_text(
        "const mk = (n) => () => ({ name: n, execute: async () => ({}) });\n"
        "export const createBashTool = mk('bash');\n"
        "export const createEditTool = mk('edit');\n"
        "export const createReadTool = mk('read');\n"
        "export const createWriteTool = mk('write');\n",
        encoding="utf-8",
    )
    return Path(node), tmp_path / "stub_nm"


def test_socket_path_uid_scoped_under_96_bytes_never_bare_tmp(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    short_home = Path("/tmp/syke-h")
    monkeypatch.setenv("HOME", str(short_home))
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setattr(ipc_mod, "IPC_DIR", short_home / ("a" * 90))

    sock, ro = socket_path_for_user("alice"), ro_socket_path_for_user("alice")
    assert sock.parent == short_home / ".syke" / "run"
    assert len(str(sock)) <= 96 and sock.name.startswith("d-")
    assert len(str(ro)) <= 96 and ro.name.startswith("r-")
    assert not short_home.exists()

    monkeypatch.setenv("HOME", str(tmp_path / ("long" * 20)))
    deep = socket_path_for_user("alice")
    assert deep.parent.resolve() != Path(tempfile.gettempdir()).resolve()
    assert deep.parent.name.startswith("syke-uid-") and len(str(deep)) <= 96


def test_uds_round_trip_streams_events_and_refuses_to_clobber_live_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _require_unix_socket()
    with _short_sock_dir() as sock_dir:
        monkeypatch.setattr(ipc_mod, "IPC_DIR", sock_dir)
        seen: list[AskEvent] = []

        def handler(db: str, q: str, on_ev) -> tuple[str, dict[str, object]]:
            assert db == "/tmp/replay-syke.db"
            if on_ev:
                on_ev(AskEvent(type="thinking", content="Looking"))
                on_ev(AskEvent(type="text", content="Warm"))
            return f"Warm:{q}", {"backend": "pi"}

        s1 = DaemonIpcServer("test_user", handler)
        assert s1.start() is True
        try:
            ans, meta = ask_via_daemon(
                user_id="test_user",
                syke_db_path="/tmp/replay-syke.db",
                question="Q?",
                on_event=seen.append,
            )
            assert ans == "Warm:Q?" and meta["transport"] == "daemon_ipc"
            assert [(e.type, e.content) for e in seen] == [
                ("thinking", "Looking"),
                ("text", "Warm"),
            ]

            # Second server on the same live bound socket must refuse to clobber it.
            assert DaemonIpcServer("test_user", lambda *_a: ("hijacked", {})).start() is False
            ans2, _ = ask_via_daemon(
                user_id="test_user", syke_db_path="/tmp/replay-syke.db", question="Live?"
            )
            assert ans2 == "Warm:Live?"
        finally:
            s1.stop()


def test_ask_worker_supervisor_kills_malformed_child_without_zombie(tmp_path: Path) -> None:
    script = 'import sys, time; sys.stdin.read(); print("not json", flush=True); time.sleep(30)'
    sup = DaemonAskWorkerSupervisor(max_workers=1, command=[sys.executable, "-c", script])
    started: list[Any] = []
    orig = sup._start_child
    sup._start_child = lambda: (c := orig(), started.append(c), c)[2]  # type: ignore[method-assign]

    with pytest.raises(DaemonAskWorkerError, match="invalid ask worker JSON"):
        sup.ask(
            user_id="test",
            syke_db_path=str(tmp_path / "syke.db"),
            question="q",
            on_event=None,
            transport_details={},
        )
    assert len(started) == 1 and started[0].poll() is not None and not sup._children


def test_restricted_ipc_token_matrix_anti_spoofing_and_forbidden_ops(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _require_unix_socket()
    with _short_sock_dir() as sock_dir:
        monkeypatch.setattr(ipc_mod, "IPC_DIR", sock_dir)
        reg = ScopedIpcRegistry()
        ask_called, peer_asks = False, []

        def _ask(*_a: Any) -> tuple[str, dict[str, object]]:
            nonlocal ask_called
            ask_called = True
            return "nope", {}

        srv = DaemonIpcServer(
            "alice",
            ask_handler=_ask,
            allow_privileged=False,
            token_registry=reg,
            peer_list_handler=lambda: {"ok": True, "peers": [{"name": "peer-box"}]},
            peer_ask_handler=lambda req: (peer_asks.append(dict(req)), {"status": "ok"})[1],
            page_save_handler=lambda _r: {
                "ok": True,
                "id": "p1",
                "page_url": "https://view.mysyke.com/#page=p1",
                "key_b64url": "STRIP",
                "direct_key_url": "https://view.mysyke.com/#k=SECRET",
            },
            page_remove_handler=lambda r: {"ok": True, "id": r["page_id"]},
            record_admit_handler=lambda r: {
                "ok": True,
                "record_id": "rec-1",
                "shared": bool(r.get("share")),
            },
        )
        assert srv.socket_path == ro_socket_path_for_user("alice") and srv.start() is True
        try:
            for extra in ({}, {"ipc_token": "0" * 64}):
                r = _raw_ipc(srv.socket_path, type="peer_list", **extra)
                assert r["type"] == "error" and "ipc_token" in r["error"]

            amb = reg.register(scopes=AMBIENT_SANDBOX_SCOPES)
            for req in (
                {"type": "ask", "syke_db_path": "/tmp/s.db", "question": "escape"},
                {"type": "share", "public": True},
                {"type": "page_save", "path": str(tmp_path / "a.html"), "direct_key": True},
                {"type": "page_save", "path": str(tmp_path / "a.html"), "public": True},
                {"type": "page_save", "path": str(tmp_path / "a.html"), "share": True},
            ):
                r = _raw_ipc(srv.socket_path, ipc_token=amb, **req)
                assert r["type"] == "error" and "forbidden" in r["error"].lower()
            assert ask_called is False

            monkeypatch.setenv("SYKE_DAEMON_RO_SOCKET", str(srv.socket_path))
            monkeypatch.setenv("SYKE_IPC_TOKEN", amb)
            saved = daemon_page_save("alice", path=str(tmp_path / "a.html"), title="T")
            assert saved["ok"] and "key_b64url" not in saved and "direct_key_url" not in saved
            with pytest.raises(DaemonIpcRemoteError, match="delete_remote=True is forbidden"):
                daemon_page_remove("alice", page_id="p1", delete_remote=True)
            with pytest.raises(DaemonIpcRemoteError, match="share=True is forbidden"):
                daemon_record_admit("alice", text="no", share=True)

            # REMOTE_READONLY scope + hop_count / visited_pubkeys anti-spoofing
            pk_a, pk_b, pk_c = "a" * 64, "b" * 64, "c" * 64
            ro = reg.register(
                scopes=REMOTE_READONLY_SCOPES, hop_count=2, visited_pubkeys=(pk_a, pk_b)
            )
            monkeypatch.setenv("SYKE_IPC_TOKEN", ro)
            assert daemon_peer_list("alice")["peers"][0]["name"] == "peer-box"
            with pytest.raises(DaemonIpcRemoteError, match="lacks required scope"):
                daemon_page_save("alice", path=str(tmp_path / "a.html"))
            with pytest.raises(DaemonIpcRemoteError, match="lacks required scope"):
                daemon_record_admit("alice", text="no")
            daemon_peer_ask(
                "alice", peer_needle="p2", question="q", hop_count=0, visited_pubkeys=[]
            )
            assert peer_asks[-1]["hop_count"] == 2 and peer_asks[-1]["visited_pubkeys"] == [
                pk_a,
                pk_b,
            ]
            daemon_peer_ask(
                "alice",
                peer_needle="p2",
                question="q2",
                hop_count=3,
                visited_pubkeys=[pk_c, pk_a.upper()],
            )
            assert peer_asks[-1]["hop_count"] == 3 and peer_asks[-1]["visited_pubkeys"] == [
                pk_a,
                pk_b,
                pk_c,
            ]

            # OWN_DEVICE_REMOTE allows record_admit + key-free page_save; revocation blocks immediately
            own = reg.register(scopes=OWN_DEVICE_REMOTE_SCOPES, remote_readonly=True, hop_count=1)
            monkeypatch.setenv("SYKE_IPC_TOKEN", own)
            assert daemon_record_admit("alice", text="phone note", share=False)["ok"] is True
            assert daemon_page_save("alice", path=str(tmp_path / "a.html"))["ok"] is True
            assert reg.revoke(own) is True
            with pytest.raises(DaemonIpcUnavailable, match="ipc_token"):
                daemon_peer_list("alice")
        finally:
            srv.stop()


def test_restricted_ipc_page_save_path_refusals_and_dos_guards(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _require_unix_socket()
    home, outside = tmp_path / "home", tmp_path / "outside"
    home.mkdir(exist_ok=True)
    outside.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("SYKE_CONTROL_ROOT", str(tmp_path / "control"))

    real_html, sym_html, out_html = home / "r.html", home / "sym.html", outside / "o.html"
    real_html.write_text("<html>ok</html>", encoding="utf-8")
    sym_html.symlink_to(real_html)
    out_html.write_text("<html>out</html>", encoding="utf-8")

    with _short_sock_dir() as sock_dir:
        monkeypatch.setattr(ipc_mod, "IPC_DIR", sock_dir)
        daemon = SykeDaemon("alice")
        daemon._start_ipc_server()
        try:
            assert daemon._ro_ipc_server is not None
            ro_sock = daemon._ro_ipc_server.socket_path
            tok = daemon.register_scoped_token(scopes=AMBIENT_SANDBOX_SCOPES)
            try:
                monkeypatch.setenv("SYKE_DAEMON_RO_SOCKET", str(ro_sock))
                monkeypatch.setenv("SYKE_IPC_TOKEN", tok)
                with pytest.raises(DaemonIpcRemoteError, match="symlinked HTML entrypoint"):
                    daemon_page_save("alice", path=str(sym_html))
                with pytest.raises(DaemonIpcRemoteError, match="outside home directory"):
                    daemon_page_save("alice", path=str(out_html))
                with pytest.raises(DaemonIpcRemoteError, match="64 KiB"):
                    daemon_record_admit("alice", text="x" * (65 * 1024), share=False)
                with pytest.raises(DaemonIpcRemoteError, match="64 character"):
                    daemon_record_admit("alice", text="ok", share=False, topic="t" * 65)

                # Oversized frame & unterminated EOF rejected cleanly
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.settimeout(3.0)
                    s.connect(str(ro_sock))
                    s.sendall(b"{" + b"a" * (IPC_MAX_REQUEST_BYTES + 16) + b"\n")
                    assert "exceeded" in json.loads(s.makefile("r").readline())["error"]
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.settimeout(3.0)
                    s.connect(str(ro_sock))
                    s.sendall(b'{"protocol":1,"user_id":"alice","type":"peer_list"}')
                    s.shutdown(socket.SHUT_WR)
                    assert "newline-terminated" in json.loads(s.makefile("r").readline())["error"]
            finally:
                daemon.revoke_scoped_token(tok)
        finally:
            daemon._stop_ipc_server()

        # Concurrency semaphore rejects excess concurrent restricted connections
        gate, entered = threading.Event(), threading.Event()
        reg = ScopedIpcRegistry()
        tok2 = reg.register(scopes=REMOTE_READONLY_SCOPES)
        bounded = DaemonIpcServer(
            "alice",
            allow_privileged=False,
            socket_path=sock_dir / "b.sock",
            token_registry=reg,
            peer_list_handler=lambda: (entered.set(), gate.wait(3.0), {"ok": True, "peers": []})[2],
            max_restricted_concurrency=1,
        )
        assert bounded.start() is True
        try:
            t1 = threading.Thread(
                target=_raw_ipc,
                args=(bounded.socket_path,),
                kwargs={"type": "peer_list", "ipc_token": tok2},
                daemon=True,
            )
            t1.start()
            assert entered.wait(2.0)
            over = _raw_ipc(bounded.socket_path, type="peer_list", ipc_token=tok2)
            assert over["type"] == "error" and "concurrency limit" in over["error"]
            gate.set()
            t1.join(2.0)
        finally:
            gate.set()
            bounded.stop()


def test_node_pi_tools_and_runtime_control_ipc_roundtrip_and_gating(tmp_path: Path) -> None:
    _require_unix_socket()
    node, nm = _find_node_and_stub_modules(tmp_path)
    admits, spawns, inspects, proposes = [], [], [], []
    reg = ScopedIpcRegistry()
    fg = reg.register(
        scopes=AMBIENT_SANDBOX_SCOPES,
        worker_depth=0,
        hop_count=0,
        visited_pubkeys=("aa" * 32,),
        allow_runtime_propose=True,
        thread_id="thr_bound",
    )
    bad_tokens = (
        (
            reg.register(scopes=AMBIENT_SANDBOX_SCOPES, worker_depth=1),
            "Background workers are forbidden",
        ),
        (reg.register(scopes=AMBIENT_SANDBOX_SCOPES, worker_depth=0), "interactive chat threads"),
        (
            reg.register(
                scopes=REMOTE_READONLY_SCOPES,
                remote_readonly=True,
                allow_runtime_propose=True,
                thread_id="t",
                hop_count=2,
            ),
            "1 hop",
        ),
        (
            reg.register(scopes=AMBIENT_SANDBOX_SCOPES, allow_runtime_propose=True, thread_id=None),
            "interactive chat threads",
        ),
    )

    with _short_sock_dir() as sock_dir:
        sock = sock_dir / "r-node.sock"
        srv = DaemonIpcServer(
            "alice",
            allow_privileged=False,
            socket_path=sock,
            token_registry=reg,
            record_admit_handler=lambda r: (
                admits.append(dict(r)),
                {"ok": True, "record_id": "rec_01"},
            )[1],
            worker_spawn_handler=lambda r: (
                spawns.append(dict(r)),
                {"ok": True, "worker_id": "wrk_01", "status": "completed", "summary": "peer done"},
            )[1],
            runtime_inspect_handler=lambda r: (
                inspects.append(dict(r)),
                {"active": {"provider": "openai", "model": "gpt-5"}},
            )[1],
            runtime_propose_handler=lambda r: (
                proposes.append(dict(r)),
                {
                    "id": "prop_01",
                    "action": r["action"],
                    "status": "pending",
                    "params": r.get("params") or {},
                },
            )[1],
        )
        assert srv.start() is True
        try:
            for tok, match in bad_tokens:
                with pytest.raises(DaemonIpcRemoteError, match=match):
                    _send_scoped_ipc_request(
                        "alice",
                        {
                            "type": "runtime_propose",
                            "action": "switch_model",
                            "thread_id": "spoof",
                            "params": {"provider": "openai", "model": "gpt-5"},
                        },
                        expected_type="runtime_propose",
                        timeout=5.0,
                        socket_path=sock,
                        ipc_token=tok,
                    )

            # Server-bound thread_id + secret stripping on runtime_propose
            _send_scoped_ipc_request(
                "alice",
                {
                    "type": "runtime_propose",
                    "action": "configure_provider",
                    "thread_id": "spoofed_thr",
                    "api_key": "sk-top",
                    "params": {
                        "provider": "gw",
                        "model": "m",
                        "needs_api_key": True,
                        "api_key": "sk-n",
                        "token": "t",
                        "secret": "s",
                        "password": "p",
                    },
                },
                expected_type="runtime_propose",
                timeout=5.0,
                socket_path=sock,
                ipc_token=fg,
            )
            assert proposes[-1]["thread_id"] == "thr_bound" and "api_key" not in proposes[-1]
            assert proposes[-1]["params"] == {"provider": "gw", "model": "m", "needs_api_key": True}

            ext_dir = tmp_path / "ext"
            ext_dir.mkdir()
            (ext_dir / "node_modules").symlink_to(nm, target_is_directory=True)
            shutil.copy2(REPO_ROOT / "syke" / "runtime" / "pi_tools.mjs", ext_dir / "pi_tools.mjs")
            harness = ext_dir / "run.mjs"
            harness.write_text(
                r"""
import { callDaemonRoIpc, createSykeToolsExtension } from "./pi_tools.mjs";
function collect(envO, ctxO = {}) {
  const prev = {};
  for (const [k, v] of Object.entries(envO)) { prev[k] = process.env[k]; process.env[k] = v; }
  const tools = [];
  createSykeToolsExtension({
    getTurnContext: () => ({ ipcToken: process.env.TOK, spaceId: "work", threadId: "thr_bound", mode: "foreground", askHop: 0, askVisited: "bbbb", ...ctxO }),
  })({ registerTool: (t) => tools.push(t) });
  for (const [k, v] of Object.entries(prev)) { if (v === undefined) delete process.env[k]; else process.env[k] = v; }
  return tools;
}
const fg = collect({ SYKE_TOOL_READONLY: "1", SYKE_SANDBOX_NO_IPC: "0", SYKE_WORKER_DEPTH: "0" });
const unt = collect({ SYKE_TOOL_READONLY: "1", SYKE_SANDBOX_NO_IPC: "1", SYKE_WORKER_DEPTH: "0" });
const wrk = collect({ SYKE_TOOL_READONLY: "1", SYKE_SANDBOX_NO_IPC: "0", SYKE_WORKER_DEPTH: "1" });
const rem = await fg.find((t) => t.name === "syke_remember").execute("1", { text: "Ship Tue", topic: "ops" });
const sp = await fg.find((t) => t.name === "spawn_worker").execute("2", { task: "CI", on_peer: "peer-b", wait: true });
const rt = fg.find((t) => t.name === "syke_runtime");
const insp = await rt.execute("3", { action: "inspect", provider: "openai" });
const prop = await rt.execute("4", { action: "propose_switch_model", provider: "anthropic", model: "claude-sonnet-4-5" });
const badMode = await collect({ SYKE_TOOL_READONLY: "1", SYKE_SANDBOX_NO_IPC: "0", SYKE_WORKER_DEPTH: "0" }, { mode: "synthesis" }).find((t) => t.name === "syke_runtime").execute("5", { action: "propose_switch_model", provider: "openai", model: "gpt-5" });
const badHop = await collect({ SYKE_TOOL_READONLY: "1", SYKE_SANDBOX_NO_IPC: "0", SYKE_WORKER_DEPTH: "0" }, { mode: "remote_interactive", askHop: 2 }).find((t) => t.name === "syke_runtime").execute("6", { action: "propose_switch_model", provider: "openai", model: "gpt-5" });
let badTokErr = null;
try { await callDaemonRoIpc({ type: "record_admit", text: "x", share: false }, { env: { ...process.env, SYKE_IPC_TOKEN: "bad" } }); }
catch (e) { badTokErr = String(e?.message || e); }
process.stdout.write(JSON.stringify({
  fgNames: fg.map((t) => t.name), untNames: unt.map((t) => t.name), wrkNames: wrk.map((t) => t.name),
  remId: rem.details?.record_id, spText: sp.content?.[0]?.text, inspText: insp.content?.[0]?.text,
  propId: prop.details?.id, badMode: Boolean(badMode.isError), badHop: Boolean(badHop.isError), badTokErr,
}));
""",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [str(node), str(harness)],
                cwd=tmp_path,
                env={
                    **os.environ,
                    "SYKE_USER": "alice",
                    "SYKE_DAEMON_RO_SOCKET": str(sock),
                    "TOK": fg,
                    "SYKE_SANDBOX_BACKEND": "restricted_js",
                },
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            assert proc.returncode == 0, proc.stderr
            out = json.loads(proc.stdout)
            assert "syke_runtime" in out["fgNames"]
            assert "syke_runtime" not in out["untNames"] and "syke_runtime" not in out["wrkNames"]
            assert (
                out["remId"] == "rec_01"
                and out["spText"] == "peer done"
                and "gpt-5" in out["inspText"]
            )
            assert out["propId"] == "prop_01" and out["badMode"] and out["badHop"]
            assert out["badTokErr"] and "ipc_token" in out["badTokErr"].lower()
            assert admits[0]["space_id"] == "work" and "aa" * 32 in spawns[0]["visited_pubkeys"]
            assert inspects[0]["provider"] == "openai" and proposes[-1]["thread_id"] == "thr_bound"
        finally:
            srv.stop()


def test_worker_depth_parent_session_local_only_and_active_summary_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_unix_socket()
    home, ws, ctrl, vault = (
        tmp_path / "home",
        tmp_path / "workspace",
        tmp_path / "control",
        tmp_path / "vault",
    )
    for d in (home / ".syke", ws, vault):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SYKE_CONTROL_ROOT", str(ctrl))
    monkeypatch.setattr(ws_mod, "WORKSPACE_ROOT", ws)
    monkeypatch.setattr(ws_mod, "SESSIONS_DIR", ctrl / "sessions")
    add_space("vault", [str(vault)], name="Vault", local_only=True, home=home)

    daemon = SykeDaemon("alice")
    tm = ThreadManager(ctrl / "threads.sqlite")
    daemon._thread_manager = tm
    legit_s, vault_s = (
        str((ctrl / "sessions" / "legit.jsonl").resolve()),
        str((ctrl / "sessions" / "vault.jsonl").resolve()),
    )
    tm.create_thread(thread_id="thr_ok", title="OK", session_file=legit_s)
    tm.create_thread(thread_id="thr_vault", title="Vault", space_id="vault", session_file=vault_s)

    spawn_calls: list[dict[str, Any]] = []
    wm = WorkerManager(
        user_id="alice", peer_ask_fn=lambda _r: {"status": "completed", "answer": "ok"}
    )
    orig_spawn = wm.spawn
    wm.spawn = lambda **kw: (
        spawn_calls.append(dict(kw)),
        orig_spawn(**kw)
        if kw.get("task") == "nested"
        else {"ok": True, "worker_id": "w1", "status": "completed"},
    )[1]  # type: ignore[method-assign]
    daemon._worker_manager = wm

    nested_check: dict[str, Any] = {}

    class _Pool:
        @contextmanager
        def acquire(self, **_kw: Any):
            class _Rt:
                is_alive = _bundled_host_active = True

                def prompt(self, _t: str, **pkw: Any) -> SimpleNamespace:
                    ctok = (pkw.get("turn_context") or {}).get("ipcToken")
                    nested_check["tok"] = ctok
                    nested_check["resp"] = _raw_ipc(
                        sock, type="worker_spawn", ipc_token=ctok, task="esc", worker_depth=0
                    )
                    return SimpleNamespace(ok=True, status="completed", output="ok", error=None)

            yield SimpleNamespace(runtime=_Rt())

    monkeypatch.setattr(
        pool_mod,
        "get_runtime_pools",
        lambda: SimpleNamespace(worker_ro=_Pool(), worker_untrusted=_Pool()),
    )
    reg = ScopedIpcRegistry()
    fg = reg.register(scopes=AMBIENT_SANDBOX_SCOPES, worker_depth=0)
    d1 = reg.register(scopes=AMBIENT_SANDBOX_SCOPES, worker_depth=1)
    rem = reg.register(scopes=REMOTE_READONLY_SCOPES, remote_readonly=True, hop_count=1)

    with _short_sock_dir() as sock_dir:
        sock = sock_dir / "r-wrk.sock"
        srv = DaemonIpcServer(
            "alice",
            allow_privileged=False,
            socket_path=sock,
            token_registry=reg,
            worker_spawn_handler=daemon._handle_ipc_worker_spawn,
        )
        assert srv.start() is True
        set_active_scoped_registry("alice", reg, sock)
        try:
            err_d = _raw_ipc(
                sock,
                type="worker_spawn",
                ipc_token=d1,
                task="x",
                worker_depth=0,
                _token_worker_depth=0,
            )
            assert err_d["type"] == "error" and "Nested background workers" in err_d["error"]

            assert (
                _raw_ipc(sock, type="worker_spawn", ipc_token=fg, task="nested", wait=True)["type"]
                == "worker_spawn"
            )
            assert (
                nested_check["resp"]["type"] == "error" and reg.verify(nested_check["tok"]) is None
            )

            _raw_ipc(
                sock,
                type="worker_spawn",
                ipc_token=fg,
                task="f1",
                thread_id="thr_ok",
                fork=True,
                parent_session_file="/etc/passwd",
            )
            assert (
                spawn_calls[-1]["fork"] is True
                and spawn_calls[-1]["parent_session_file"] == legit_s
            )

            _raw_ipc(
                sock,
                type="worker_spawn",
                ipc_token=fg,
                task="f2",
                thread_id="thr_vault",
                fork=True,
                parent_session_file=vault_s,
            )
            assert (
                spawn_calls[-1]["fork"] is False and spawn_calls[-1]["parent_session_file"] is None
            )

            err_v = _raw_ipc(
                sock, type="worker_spawn", ipc_token=rem, task="v", thread_id="thr_vault"
            )
            assert err_v["type"] == "error" and "local_only" in err_v["error"].lower()
        finally:
            set_active_scoped_registry("alice", None)
            srv.stop()

    # WorkerManager.active_summary_for_thread delivers full 4,000-char findings once without cross-thread leak
    wm2 = WorkerManager(user_id="alice")
    w_done = WorkerRecord(
        "w_done",
        "thr_a",
        "peer",
        "Ask",
        "t",
        target_peer="p",
        status="completed",
        summary="FIND: " + "A" * 4000 + " TAIL",
        created_at=1.0,
    )
    w_other = WorkerRecord(
        "w_oth",
        "thr_b",
        "local",
        "O",
        "t",
        status="completed",
        summary="OTHER_SECRET",
        created_at=2.0,
    )
    wm2._workers.update({"w_done": w_done, "w_oth": w_other})
    s1 = wm2.active_summary_for_thread("thr_a")
    assert "FIND:" in s1 and "TAIL" in s1 and "[truncated]" not in s1 and "OTHER_SECRET" not in s1
    assert w_done.delivered_to_thread is True and w_other.delivered_to_thread is False
    assert wm2.active_summary_for_thread("thr_a") == ""


def test_canonical_devices_peers_schema_own_device_parity_and_local_only_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, vault = tmp_path / "home", tmp_path / "home" / "vault"
    vault.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SYKE_CONTROL_ROOT", str(tmp_path / "control"))

    dev = load_or_create_device_identity(home=home)
    state = load_devices_state(home=home)
    state["owner_pubkey"], state["this_device"] = (
        "f" * 64,
        {"pubkey": dev.pubkey_hex, "name": "mini", "cert_json": "{}"},
    )
    save_devices_state(state, home=home)

    own_pk, rev_pk, friend_pk = "c" * 64, "e" * 64, "1" * 64
    register_paired_peer(
        peer_pubkey=own_pk, peer_name="iPhone", peer_os="iOS", cert_json="{}", home=home
    )
    state = load_devices_state(home=home)
    assert "devices" not in state and state["peers"][own_pk]["role"] == "own_device"
    state["peers"][rev_pk] = {"pubkey": rev_pk, "name": "Old", "role": "own_device"}
    state["revoked"] = {rev_pk: 1_800_000_000}
    state["peers"][friend_pk] = {"pubkey": friend_pk, "name": "Friend", "role": "friend_device"}
    save_devices_state(state, home=home)

    assert (
        is_own_device_peer(state, own_pk)
        and not is_own_device_peer(state, rev_pk)
        and not is_own_device_peer(state, friend_pk)
    )
    assert own_device_peer_pubkeys(state) == [own_pk]

    tm, captured = ThreadManager(tmp_path / "threads.sqlite"), []
    monkeypatch.setattr(
        sync_mod,
        "_run_local_sidekick_ask",
        lambda **kw: (captured.append(kw), {"ok": True, "answer": "ok"})[1],
    )
    monkeypatch.setattr(sync_mod, "queue_envelope_to_peers", lambda **_kw: ["e1"])

    def _run(pk: str, hop: int) -> bool:
        env = ValidatedEnvelope(
            sender_pubkey=pk,
            sender_name="peer",
            envelope_id=f"e-{pk[:4]}-{hop}",
            msg_type="task/request",
            wire_type="task/request",
            proto="syke.protocol.v2",
            sent_at=int(time.time()),
            ttl_s=600,
            hop_count=hop,
            visited_pubkeys=(),
            payload={"task_id": f"j-{pk[:4]}-{hop}", "question": "Remember"},
        )
        assert sync_mod.execute_remote_ask_job(env, home=home, thread_manager=tm) is True
        return bool(captured[-1]["allow_remember"])

    assert _run(own_pk, 1) is True
    assert _run(own_pk, 2) is False and _run(rev_pk, 1) is False and _run(friend_pk, 1) is False

    add_space("vault", [str(vault)], name="Vault", local_only=True, home=home)
    daemon = SykeDaemon("alice")
    with pytest.raises(PermissionError, match="local_only"):
        daemon._handle_ipc_record_admit(
            {
                "text": "secret",
                "space_id": "vault",
                "_restricted": True,
                "_token_remote_readonly": True,
            }
        )
    assert (
        daemon._handle_ipc_record_admit(
            {"text": "Phone note", "_restricted": True, "_token_remote_readonly": True}
        )["ok"]
        is True
    )
