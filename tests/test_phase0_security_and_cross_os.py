"""Phase 0 security and cross-OS hygiene regression tests."""

from __future__ import annotations

import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from syke.daemon import daemon as daemon_mod
from syke.daemon import ipc as ipc_mod
from syke.daemon.ask_workers import DaemonAskWorkerSupervisor
from syke.daemon.web import _Server, make_handler
from syke.runtime import sandbox as sandbox_mod


def test_ipc_socket_path_never_uses_world_writable_tmp(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Long IPC paths use a per-user runtime subdir (<=96 bytes), never bare gettempdir()."""
    short_home = Path("/tmp/syke-h")
    monkeypatch.setenv("HOME", str(short_home))
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setattr(ipc_mod, "IPC_DIR", short_home / ("a" * 90))

    sock_path = ipc_mod.socket_path_for_user("alice")
    tmp_root = Path(tempfile.gettempdir()).resolve()
    assert sock_path.parent == short_home / ".syke" / "run"
    assert len(str(sock_path)) <= 96
    assert sock_path.name.startswith("d-")
    assert sock_path.name.endswith(".sock")
    # Pure path helper must NOT create directories during read-only inspection
    assert not short_home.exists()
    # Even when HOME itself is >80 chars, fallback is a UID-scoped subdir, never bare gettempdir()
    deep_home = tmp_path / ("long" * 20)
    monkeypatch.setenv("HOME", str(deep_home))
    deep_sock = ipc_mod.socket_path_for_user("alice")
    assert deep_sock.parent.resolve() != tmp_root
    assert deep_sock.parent.name.startswith("syke-uid-")
    assert len(str(deep_sock)) <= 96


def test_sandbox_denies_network_keys_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Model tools inside Seatbelt must never read ~/.syke/network/keys."""
    monkeypatch.setenv("HOME", str(tmp_path))
    denied = sandbox_mod._credential_deny_paths()
    expected = str((tmp_path / ".syke" / "network" / "keys").resolve())
    assert expected in denied


def test_web_server_rejects_cross_origin_requests(tmp_path: Path) -> None:
    """Cross-origin Origin headers must be rejected with 403 even on localhost."""
    html_path = tmp_path / "index.html"
    html_path.write_text("<html></html>", encoding="utf-8")
    handler = make_handler("tester", html_path)
    server = _Server(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # Allowed same-origin localhost Origin passes Host/Origin gate
        req_ok = Request(
            f"http://127.0.0.1:{port}/favicon.ico",
            headers={"Origin": f"http://127.0.0.1:{port}"},
        )
        with urlopen(req_ok, timeout=2) as resp:
            assert resp.status in {200, 204}

        # Evil cross-origin header rejected with 403
        req_bad = Request(
            f"http://127.0.0.1:{port}/api/health",
            headers={"Origin": "https://evil.example"},
        )
        with pytest.raises(HTTPError) as exc_info:
            urlopen(req_bad, timeout=2)
        assert exc_info.value.code == 403

        # Rogue local dev server on another localhost port rejected with 403
        req_bad_port = Request(
            f"http://127.0.0.1:{port}/api/health",
            headers={"Origin": f"http://127.0.0.1:{port + 1}"},
        )
        with pytest.raises(HTTPError) as exc_port:
            urlopen(req_bad_port, timeout=2)
        assert exc_port.value.code == 403
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_ask_worker_supervisor_reads_pipes_via_threads(tmp_path: Path) -> None:
    """Thread-based pipe pump returns result and streams events without selectors on pipes."""
    worker_script = tmp_path / "echo_worker.py"
    worker_script.write_text(
        "import json, sys\n"
        "req = json.loads(sys.stdin.read())\n"
        "sys.stderr.write('diag line\\n')\n"
        "sys.stderr.flush()\n"
        "print(json.dumps({'type': 'event', 'event': {'type': 'text', 'content': 'hi'}}), flush=True)\n"
        "print(json.dumps({'type': 'result', 'answer': 'ok:' + req['question'], 'metadata': {'fast': True}}), flush=True)\n",
        encoding="utf-8",
    )
    sup = DaemonAskWorkerSupervisor(max_workers=2, command=[sys.executable, str(worker_script)])
    events: list[str] = []
    answer, meta = sup.ask(
        user_id="tester",
        syke_db_path=str(tmp_path / "syke.db"),
        question="ping",
        on_event=lambda ev: events.append(ev.content),
        transport_details={"source": "unit"},
    )
    assert answer == "ok:ping"
    assert events == ["hi"]
    assert meta["fast"] is True


def test_daemon_install_raises_clear_error_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(daemon_mod.sys, "platform", "win32")
    with pytest.raises(RuntimeError, match="Windows"):
        daemon_mod.install_and_start("tester")


def test_ipc_enabled_false_when_unix_sockets_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ipc_mod, "_ThreadingUnixStreamServer", None)
    srv = ipc_mod.DaemonIpcServer("tester", ask_handler=lambda *a: ("", {}))
    assert srv.enabled is False
    assert srv.start() is False
    assert hasattr(socket, "SOCK_STREAM")
    assert time.time() > 0
