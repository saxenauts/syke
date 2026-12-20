"""Step 1 security, token-scoped IPC, cross-platform sandbox, child PATH, and cold-start tests."""

from __future__ import annotations

import io
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from syke import config as config_mod
from syke.daemon import ipc as ipc_mod
from syke.daemon.daemon import SykeDaemon
from syke.daemon.ipc import (
    AMBIENT_SANDBOX_SCOPES,
    IPC_PROTOCOL_VERSION,
    REMOTE_READONLY_SCOPES,
    DaemonIpcRemoteError,
    DaemonIpcServer,
    DaemonIpcUnavailable,
    ScopedIpcRegistry,
    daemon_ipc_status,
    daemon_memex_peer,
    daemon_page_list,
    daemon_page_remove,
    daemon_page_save,
    daemon_peer_ask,
    daemon_peer_inspect,
    daemon_peer_job_get,
    daemon_peer_jobs,
    daemon_peer_list,
    daemon_peer_notes,
    daemon_peer_ping,
    daemon_record_admit,
    daemon_status_snapshot,
    ro_socket_path_for_user,
    set_active_scoped_registry,
    socket_path_for_user,
)
from syke.llm import pi_catalog, pi_client, pi_install
from syke.runtime import child_env
from syke.runtime import sandbox as sandbox_mod


def _unix_socket_bind_is_available(path: Path) -> bool:
    if not hasattr(socket, "AF_UNIX"):
        return False
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.bind(str(path))
    except OSError:
        return False
    finally:
        probe.close()
        path.unlink(missing_ok=True)
    return True


def _raw_ipc_call(socket_path: Path, payload: dict[str, Any]) -> dict[str, Any]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(3.0)
        sock.connect(str(socket_path))
        sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        with sock.makefile("r", encoding="utf-8") as reader:
            line = reader.readline()
    return json.loads(line)


def test_ro_socket_path_for_user_sibling_and_short_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    short_dir = Path("/tmp/syke-ipc")
    monkeypatch.setattr(ipc_mod, "IPC_DIR", short_dir)
    assert ro_socket_path_for_user("alice") == short_dir / "daemon-alice-ro.sock"
    assert socket_path_for_user("alice") == short_dir / "daemon-alice.sock"

    long_dir = tmp_path / ("very_long_segment_" * 6)
    monkeypatch.setattr(ipc_mod, "IPC_DIR", long_dir)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    ro_short = ro_socket_path_for_user("alice")
    assert len(str(ro_short)) <= 96
    assert ro_short.name.startswith("r-")
    assert ro_short.name.endswith(".sock")


def test_restricted_socket_requires_token_and_rejects_ask_share_direct_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(ipc_mod, "IPC_DIR", tmp_path)
    if not _unix_socket_bind_is_available(ro_socket_path_for_user("bind-probe")):
        pytest.skip("Unix domain sockets unavailable")

    registry = ScopedIpcRegistry()
    ask_called = False

    def _ask_handler(_db: str, _q: str, _cb: Any) -> tuple[str, dict[str, object]]:
        nonlocal ask_called
        ask_called = True
        return "should never run", {}

    def _page_save_handler(req: dict[str, Any]) -> dict[str, Any]:
        return {
            "ok": True,
            "id": "abc123def456",
            "page_url": "https://view.mysyke.com/#page=abc123def456",
            "path": req.get("path"),
            # Even if a handler accidentally returned secret fields, server strips them:
            "key_b64url": "MUST_BE_STRIPPED",
            "direct_key_url": "https://view.mysyke.com/#b=1&k=SECRET",
        }

    server = DaemonIpcServer(
        "alice",
        ask_handler=_ask_handler,
        allow_privileged=False,
        token_registry=registry,
        peer_list_handler=lambda: {"ok": True, "peers": []},
        page_save_handler=_page_save_handler,
    )
    assert server.socket_path == ro_socket_path_for_user("alice")
    assert server.start() is True
    try:
        # 1. Missing token rejected
        resp = _raw_ipc_call(
            server.socket_path,
            {"protocol": IPC_PROTOCOL_VERSION, "user_id": "alice", "type": "peer_list"},
        )
        assert resp["type"] == "error"
        assert "ipc_token" in resp["error"]

        # 2. Forged token rejected
        resp_forged = _raw_ipc_call(
            server.socket_path,
            {
                "protocol": IPC_PROTOCOL_VERSION,
                "user_id": "alice",
                "type": "peer_list",
                "ipc_token": "0" * 64,
            },
        )
        assert resp_forged["type"] == "error"
        assert "ipc_token" in resp_forged["error"]

        # 3. Valid full ambient token STILL cannot call `ask` or `share`
        ambient_token = registry.register(scopes=AMBIENT_SANDBOX_SCOPES)
        resp_ask = _raw_ipc_call(
            server.socket_path,
            {
                "protocol": IPC_PROTOCOL_VERSION,
                "user_id": "alice",
                "type": "ask",
                "syke_db_path": "/tmp/syke.db",
                "question": "escape?",
                "ipc_token": ambient_token,
            },
        )
        assert resp_ask["type"] == "error"
        assert "forbidden" in resp_ask["error"].lower()
        assert ask_called is False

        resp_share = _raw_ipc_call(
            server.socket_path,
            {
                "protocol": IPC_PROTOCOL_VERSION,
                "user_id": "alice",
                "type": "share",
                "public": True,
                "ipc_token": ambient_token,
            },
        )
        assert resp_share["type"] == "error"
        assert "forbidden" in resp_share["error"].lower()

        # 4. page_save rejects direct_key / public / share flags
        for forbidden_flag in ("direct_key", "public", "share"):
            resp_bad_page = _raw_ipc_call(
                server.socket_path,
                {
                    "protocol": IPC_PROTOCOL_VERSION,
                    "user_id": "alice",
                    "type": "page_save",
                    "path": str(tmp_path / "index.html"),
                    forbidden_flag: True,
                    "ipc_token": ambient_token,
                },
            )
            assert resp_bad_page["type"] == "error"
            assert "forbidden" in resp_bad_page["error"].lower()

        # 5. Key-free page_save succeeds and strips any raw key fields
        monkeypatch.setenv("SYKE_DAEMON_RO_SOCKET", str(server.socket_path))
        monkeypatch.setenv("SYKE_IPC_TOKEN", ambient_token)
        saved = daemon_page_save("alice", path=str(tmp_path / "index.html"), title="Report")
        assert saved["ok"] is True
        assert saved["page_url"] == "https://view.mysyke.com/#page=abc123def456"
        assert "key_b64url" not in saved
        assert "direct_key_url" not in saved

        # 6. Revoked token is immediately rejected
        assert registry.revoke(ambient_token) is True
        with pytest.raises(DaemonIpcUnavailable, match="ipc_token"):
            daemon_peer_list("alice")
    finally:
        server.stop()


def test_restricted_socket_enforces_scopes_and_all_new_client_helpers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(ipc_mod, "IPC_DIR", tmp_path)
    if not _unix_socket_bind_is_available(ro_socket_path_for_user("bind-probe")):
        pytest.skip("Unix domain sockets unavailable")

    registry = ScopedIpcRegistry()
    server = DaemonIpcServer(
        "alice",
        allow_privileged=False,
        token_registry=registry,
        peer_list_handler=lambda: {"ok": True, "peers": [{"name": "peer-box"}]},
        peer_ping_handler=lambda needle, timeout_s: [
            {"name": needle or "peer-box", "awake": True, "rtt_ms": 12, "timeout_s": timeout_s}
        ],
        peer_ask_handler=lambda req: {"status": "completed", "question": req["question"]},
        peer_jobs_handler=lambda limit: {
            "ok": True,
            "count": 1,
            "limit": limit,
            "jobs": [{"job_id": "ask_1", "status": "completed"}],
        },
        peer_job_get_handler=lambda req: {
            "job_id": req["job_id"],
            "status": "completed",
            "wait_s_seen": req["wait_s"],
        },
        peer_notes_handler=lambda needle, limit: {
            "ok": True,
            "peer": needle,
            "limit": limit,
            "notes": [{"summary": "note-1"}],
        },
        peer_inspect_handler=lambda needle: {"ok": True, "peer": {"name": needle}},
        memex_peer_handler=lambda needle: {"ok": True, "peer": {"name": needle}, "notes": []},
        status_snapshot_handler=lambda: {"ok": True, "schema": "syke.orientation.v1"},
        page_save_handler=lambda req: {
            "ok": True,
            "id": "p1",
            "page_url": "https://view.mysyke.com/#page=p1",
            "title": req.get("title"),
            "ttl_days": req.get("ttl_days"),
        },
        page_list_handler=lambda: {"ok": True, "count": 1, "pages": [{"id": "p1"}]},
        page_remove_handler=lambda req: {
            "ok": True,
            "id": req["page_id"],
            "remote_deleted": bool(req.get("delete_remote")),
        },
        record_admit_handler=lambda req: {
            "ok": True,
            "record_id": "rec-1",
            "text": req["text"],
            "shared": bool(req.get("share")),
        },
    )
    assert server.start() is True
    try:
        monkeypatch.setenv("SYKE_DAEMON_RO_SOCKET", str(server.socket_path))

        # peer_read scope: all peer/status reads allowed; page & record denied
        peer_tok = registry.register(scopes=REMOTE_READONLY_SCOPES)
        monkeypatch.setenv("SYKE_IPC_TOKEN", peer_tok)

        assert daemon_peer_list("alice")["peers"][0]["name"] == "peer-box"
        assert daemon_peer_ping("alice", peer_needle="peer-box")[0]["awake"] is True
        assert (
            daemon_peer_ping("alice", peer_needle="peer-box", timeout_s=0.0)[0]["timeout_s"] == 0.0
        )
        assert (
            daemon_peer_ask("alice", peer_needle="peer-box", question="hi")["status"] == "completed"
        )
        assert daemon_peer_jobs("alice", limit=5)["jobs"][0]["job_id"] == "ask_1"
        job_res = daemon_peer_job_get("alice", job_id="ask_1", wait_s=0.0)
        assert job_res == {"job_id": "ask_1", "status": "completed", "wait_s_seen": 0.0}
        assert daemon_peer_notes("alice", peer_needle="peer-box")["notes"][0]["summary"] == "note-1"
        assert daemon_peer_inspect("alice", peer_needle="peer-box")["peer"]["name"] == "peer-box"
        assert daemon_memex_peer("alice", peer_needle="peer-box")["peer"]["name"] == "peer-box"
        assert daemon_status_snapshot("alice")["schema"] == "syke.orientation.v1"

        with pytest.raises(DaemonIpcRemoteError, match="lacks required scope"):
            daemon_page_save("alice", path="/tmp/a.html")
        with pytest.raises(DaemonIpcRemoteError, match="lacks required scope"):
            daemon_page_list("alice")
        with pytest.raises(DaemonIpcRemoteError, match="lacks required scope"):
            daemon_page_remove("alice", page_id="p1")
        with pytest.raises(DaemonIpcRemoteError, match="lacks required scope"):
            daemon_record_admit("alice", text="hello")

        # page_manage scope: page_save/list/local page_remove allowed; delete_remote=True forbidden
        page_tok = registry.register(scopes={"page_manage"})
        monkeypatch.setenv("SYKE_IPC_TOKEN", page_tok)
        assert daemon_page_save("alice", path="/tmp/a.html", title="T", ttl_days=7)["id"] == "p1"
        assert daemon_page_list("alice")["count"] == 1
        assert (
            daemon_page_remove("alice", page_id="p1", delete_remote=False)["remote_deleted"]
            is False
        )
        with pytest.raises(DaemonIpcRemoteError, match="delete_remote=True is forbidden"):
            daemon_page_remove("alice", page_id="p1", delete_remote=True)
        with pytest.raises(DaemonIpcRemoteError, match="lacks required scope"):
            daemon_peer_list("alice")
        with pytest.raises(DaemonIpcRemoteError, match="lacks required scope"):
            daemon_peer_jobs("alice")
        with pytest.raises(DaemonIpcRemoteError, match="lacks required scope"):
            daemon_record_admit("alice", text="blocked")

        # record_admit scope: local record_admit allowed; share=True forbidden on restricted socket
        rec_tok = registry.register(scopes={"record_admit"})
        monkeypatch.setenv("SYKE_IPC_TOKEN", rec_tok)
        rec = daemon_record_admit("alice", text="shipped step 1", share=False)
        assert rec == {"ok": True, "record_id": "rec-1", "text": "shipped step 1", "shared": False}
        with pytest.raises(DaemonIpcRemoteError, match="share=True is forbidden"):
            daemon_record_admit("alice", text="broadcast blocked", share=True)
        with pytest.raises(DaemonIpcRemoteError, match="lacks required scope"):
            daemon_peer_list("alice")
        with pytest.raises(DaemonIpcRemoteError, match="lacks required scope"):
            daemon_page_list("alice")
    finally:
        server.stop()


def test_restricted_socket_enforces_hop_count_and_visited_pubkeys_against_spoofing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(ipc_mod, "IPC_DIR", tmp_path)
    if not _unix_socket_bind_is_available(ro_socket_path_for_user("bind-probe")):
        pytest.skip("Unix domain sockets unavailable")

    registry = ScopedIpcRegistry()
    observed: list[dict[str, Any]] = []

    def _peer_ask(req: dict[str, Any]) -> dict[str, Any]:
        observed.append(dict(req))
        return {"status": "completed", "hop_seen": req["hop_count"]}

    server = DaemonIpcServer(
        "alice",
        allow_privileged=False,
        token_registry=registry,
        peer_ask_handler=_peer_ask,
    )
    assert server.start() is True
    try:
        pk_a = "a" * 64
        pk_b = "b" * 64
        pk_c = "c" * 64
        tok = registry.register(
            scopes=REMOTE_READONLY_SCOPES,
            hop_count=2,
            visited_pubkeys=(pk_a, pk_b),
        )
        monkeypatch.setenv("SYKE_DAEMON_RO_SOCKET", str(server.socket_path))
        monkeypatch.setenv("SYKE_IPC_TOKEN", tok)

        # Spoof attempt: caller sends hop_count=0 and empty visited_pubkeys
        daemon_peer_ask(
            "alice",
            peer_needle="peer-two",
            question="try to bypass hop guard",
            hop_count=0,
            visited_pubkeys=[],
        )
        assert observed[-1]["hop_count"] == 2
        assert observed[-1]["visited_pubkeys"] == [pk_a, pk_b]

        # Caller sends higher hop and extra pubkey -> max(hop) and union(visited)
        daemon_peer_ask(
            "alice",
            peer_needle="peer-two",
            question="higher hop + extra visited",
            hop_count=3,
            visited_pubkeys=[pk_c, pk_a.upper()],
        )
        assert observed[-1]["hop_count"] == 3
        assert observed[-1]["visited_pubkeys"] == [pk_a, pk_b, pk_c]
    finally:
        server.stop()


def test_daemon_starts_both_privileged_and_restricted_ipc_servers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(ipc_mod, "IPC_DIR", tmp_path / "ipc")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("SYKE_CONTROL_ROOT", str(tmp_path / "control"))
    (tmp_path / "home").mkdir(parents=True, exist_ok=True)
    if not _unix_socket_bind_is_available(ro_socket_path_for_user("bind-probe")):
        pytest.skip("Unix domain sockets unavailable")

    daemon = SykeDaemon("alice")
    daemon._start_ipc_server()
    try:
        assert daemon._ipc_server is not None
        assert daemon._ro_ipc_server is not None
        assert daemon._ipc_server.socket_path.exists()
        assert daemon._ro_ipc_server.socket_path.exists()
        assert daemon._ro_ipc_server.allow_privileged is False

        with daemon.scoped_ipc_token(scopes=AMBIENT_SANDBOX_SCOPES) as tok:
            monkeypatch.setenv("SYKE_DAEMON_RO_SOCKET", str(daemon._ro_ipc_server.socket_path))
            monkeypatch.setenv("SYKE_IPC_TOKEN", tok)

            snap = daemon_status_snapshot("alice")
            assert snap["ok"] is True
            assert snap["schema"] == "syke.orientation.v1"

            admitted = daemon_record_admit("alice", text="durable fact from sandbox", share=False)
            assert admitted["ok"] is True
            record_file = tmp_path / "control" / "records" / f"{admitted['record_id']}.json"
            assert record_file.is_file()
            assert "durable fact from sandbox" in record_file.read_text(encoding="utf-8")

        # Token is revoked automatically after exiting context manager
        with pytest.raises(DaemonIpcUnavailable, match="ipc_token"):
            daemon_status_snapshot("alice")
    finally:
        daemon._stop_ipc_server()


def test_seatbelt_profile_allows_ro_socket_denies_priv_socket_and_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    ws = tmp_path / "workspace"
    ctrl = tmp_path / "control"
    rt = ctrl / "runtime"
    (home / ".config" / "gh-work").mkdir(parents=True)
    (home / ".config" / "syke").mkdir(parents=True)
    (home / ".codex").mkdir(parents=True)
    (home / ".claude").mkdir(parents=True)
    (home / ".kube").mkdir(parents=True)
    (home / ".docker").mkdir(parents=True)
    ws.mkdir()
    rt.mkdir(parents=True)

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(ipc_mod, "IPC_DIR", home / ".config" / "syke")

    priv_sock = (home / ".config" / "syke" / "daemon-alice.sock").resolve()
    ro_sock = (home / ".config" / "syke" / "daemon-alice-ro.sock").resolve()

    # Check credential denylist includes all expanded stores + gh* discovery
    denied = sandbox_mod._credential_deny_paths()
    assert str((home / ".claude").resolve()) not in denied
    for expected in (
        home / ".config" / "gh",
        home / ".config" / "gh-work",
        home / ".codex" / "auth.json",
        home / ".claude" / ".credentials.json",
        home / ".claude" / ".credentials.json.sealed",
        home / ".claude" / "credentials.json",
        home / ".claude" / "auth.json",
        home / ".claude.json",
        home / ".kube",
        home / ".docker",
        home / ".npmrc",
        home / ".pypirc",
    ):
        assert str(expected.resolve()) in denied

    # RW profile with RO socket: denies priv_sock, allows ro_sock, denies .env read & write,
    # scopes signal to same-sandbox, and denies loopback web server port.
    sb_rw = sandbox_mod.generate_seatbelt_profile(
        ws, control_root=ctrl, runtime_root=rt, remote_readonly=False, daemon_socket_path=ro_sock
    )
    assert "(allow signal (target same-sandbox))" in sb_rw
    assert "\n(allow signal)\n" not in sb_rw
    assert f'(deny network-outbound (remote unix-socket (path-literal "{priv_sock}")))' in sb_rw
    assert f'(allow network-outbound (remote unix-socket (path-literal "{ro_sock}")))' in sb_rw
    assert f'(allow file-read-metadata (literal "{ro_sock}"))' in sb_rw
    assert (
        f'(allow network-outbound (remote unix-socket (path-literal "{priv_sock}")))' not in sb_rw
    )
    assert '(deny file-read* (regex #"/\\.env($|\\.|/|rc$)"))' in sb_rw
    assert '(deny file-write* (regex #"/\\.env($|\\.|/|rc$)"))' in sb_rw
    assert '(deny network-outbound (remote ip "localhost:' in sb_rw

    # Passing privileged socket directly MUST NOT allow it even in remote_readonly mode!
    sb_bad = sandbox_mod.generate_seatbelt_profile(
        ws, control_root=ctrl, runtime_root=rt, remote_readonly=True, daemon_socket_path=priv_sock
    )
    assert (
        f'(allow network-outbound (remote unix-socket (path-literal "{priv_sock}")))' not in sb_bad
    )
    assert f'(deny network-outbound (remote unix-socket (path-literal "{priv_sock}")))' in sb_bad

    # On macOS, verify kernel Seatbelt enforcement end-to-end
    if sandbox_mod.sandbox_available():
        (ws / ".env").write_text("TOP_SECRET=1\n", encoding="utf-8")
        (ws / ".env.local").write_text("LOCAL_SECRET=2\n", encoding="utf-8")
        (ws / ".envrc").write_text("DIRENV_SECRET=3\n", encoding="utf-8")
        (ws / "child_env.py").write_text("SAFE_CODE = True\n", encoding="utf-8")
        (home / ".codex" / "auth.json").write_text('{"token":"secret"}\n', encoding="utf-8")
        (home / ".codex" / "config.toml").write_text("model = 'ok'\n", encoding="utf-8")
        (home / ".claude" / ".credentials.json").write_text("claude-secret\n", encoding="utf-8")
        (home / ".claude" / "settings-custom.json").write_text("claude-token\n", encoding="utf-8")
        (home / ".claude.json").write_text('{"oauthAccount":"secret"}\n', encoding="utf-8")
        (home / ".claude" / "projects" / "demo").mkdir(parents=True, exist_ok=True)
        (home / ".claude" / "projects" / "demo" / "session.jsonl").write_text(
            '{"type":"user"}\n', encoding="utf-8"
        )
        (home / ".kube" / "config").write_text("kube-secret\n", encoding="utf-8")
        (home / ".docker" / "config.json").write_text("docker-secret\n", encoding="utf-8")
        (home / ".npmrc").write_text("//registry/:_authToken=secret\n", encoding="utf-8")
        (home / ".pypirc").write_text("password = secret\n", encoding="utf-8")
        (home / ".config" / "gh-work" / "hosts.yml").write_text(
            "oauth_token: x\n", encoding="utf-8"
        )

        prof_path = tmp_path / "rw.sb"
        prof_path.write_text(sb_rw, encoding="utf-8")

        for secret_file in (
            ws / ".env",
            ws / ".env.local",
            ws / ".envrc",
            home / ".codex" / "auth.json",
            home / ".claude" / ".credentials.json",
            home / ".claude" / "settings-custom.json",
            home / ".claude.json",
            home / ".kube" / "config",
            home / ".docker" / "config.json",
            home / ".npmrc",
            home / ".pypirc",
            home / ".config" / "gh-work" / "hosts.yml",
        ):
            r = subprocess.run(
                ["/usr/bin/sandbox-exec", "-f", str(prof_path), "/bin/cat", str(secret_file)],
                capture_output=True,
                text=True,
                check=False,
            )
            assert r.returncode != 0, f"Seatbelt unexpectedly allowed reading {secret_file}"
            assert r.stdout == ""

        # Renaming `.env` inside writable workspace MUST be blocked by Seatbelt write-deny!
        mv_env = subprocess.run(
            [
                "/usr/bin/sandbox-exec",
                "-f",
                str(prof_path),
                "/bin/mv",
                str(ws / ".env"),
                str(ws / "renamed_secret.txt"),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert mv_env.returncode != 0
        assert (ws / ".env").exists()
        assert not (ws / "renamed_secret.txt").exists()

        # Connecting to the local web server port MUST be blocked inside local tool sandbox!
        web_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        web_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        web_sock.bind(("127.0.0.1", 0))
        web_port = web_sock.getsockname()[1]
        web_sock.listen(2)
        try:
            monkeypatch.setenv("SYKE_WEB_PORT", str(web_port))
            sb_web = sandbox_mod.generate_seatbelt_profile(
                ws, control_root=ctrl, runtime_root=rt, remote_readonly=False
            )
            web_prof = tmp_path / "web.sb"
            web_prof.write_text(sb_web, encoding="utf-8")
            web_probe = subprocess.run(
                [
                    "/usr/bin/sandbox-exec",
                    "-f",
                    str(web_prof),
                    "/usr/bin/python3",
                    "-c",
                    f"import socket; socket.create_connection(('127.0.0.1', {web_port}), timeout=1); print('OPEN')",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            assert web_probe.returncode != 0
            assert "OPEN" not in web_probe.stdout
        finally:
            web_sock.close()
            monkeypatch.delenv("SYKE_WEB_PORT", raising=False)

        for ok_file, expected_text in (
            (ws / "child_env.py", "SAFE_CODE = True\n"),
            (home / ".codex" / "config.toml", "model = 'ok'\n"),
            (home / ".claude" / "projects" / "demo" / "session.jsonl", '{"type":"user"}\n'),
        ):
            r = subprocess.run(
                ["/usr/bin/sandbox-exec", "-f", str(prof_path), "/bin/cat", str(ok_file)],
                capture_output=True,
                text=True,
                check=False,
            )
            assert r.returncode == 0, f"Seatbelt unexpectedly blocked {ok_file}: {r.stderr}"
            assert r.stdout == expected_text

        # Real Unix socket enforcement inside Seatbelt (use short /tmp dir to stay <104 bytes)
        if _unix_socket_bind_is_available(ro_socket_path_for_user("seatbelt-sock-probe")):
            # Bind under a short temp dir if tmp_path is deep
            import tempfile

            with tempfile.TemporaryDirectory(prefix="sykesb-") as short_td:
                sdir = Path(short_td).resolve()
                psock = sdir / "daemon-alice.sock"
                rsock = sdir / "daemon-alice-ro.sock"
                sb_sock = sandbox_mod.generate_seatbelt_profile(
                    ws,
                    control_root=ctrl,
                    runtime_root=rt,
                    remote_readonly=False,
                    daemon_socket_path=rsock,
                )
                sock_prof = sdir / "sock.sb"
                sock_prof.write_text(sb_sock, encoding="utf-8")
                s_priv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s_ro = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s_priv.bind(str(psock))
                s_priv.listen(1)
                s_ro.bind(str(rsock))
                s_ro.listen(1)
                try:
                    py_code = (
                        "import socket, sys; s = socket.socket(socket.AF_UNIX); "
                        "s.connect(sys.argv[1]); print('OK')"
                    )
                    res_priv = subprocess.run(
                        [
                            "/usr/bin/sandbox-exec",
                            "-f",
                            str(sock_prof),
                            "/usr/bin/python3",
                            "-c",
                            py_code,
                            str(psock),
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    assert res_priv.returncode != 0
                    assert "OK" not in res_priv.stdout

                    res_ro = subprocess.run(
                        [
                            "/usr/bin/sandbox-exec",
                            "-f",
                            str(sock_prof),
                            "/usr/bin/python3",
                            "-c",
                            py_code,
                            str(rsock),
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    assert res_ro.returncode == 0, res_ro.stderr
                    assert res_ro.stdout.strip() == "OK"
                finally:
                    s_priv.close()
                    s_ro.close()


def test_cross_platform_sandbox_backend_and_fail_closed_pi_client(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 1. Cross-platform sandbox_backend() detection + cached Linux userns probe
    monkeypatch.setattr(sandbox_mod, "sandbox_available", lambda: True)
    assert sandbox_mod.sandbox_backend() == "seatbelt"

    monkeypatch.setattr(sandbox_mod, "sandbox_available", lambda: False)
    monkeypatch.setattr(sandbox_mod.sys, "platform", "linux")
    monkeypatch.setattr(
        sandbox_mod.shutil, "which", lambda name: "/usr/bin/bwrap" if name == "bwrap" else None
    )
    sandbox_mod._probe_bwrap_usable.cache_clear()
    monkeypatch.setattr(sandbox_mod, "_probe_bwrap_usable", lambda _bin: True)
    assert sandbox_mod.sandbox_backend() == "bwrap"

    # When AppArmor / Docker blocks unprivileged userns, probe fails -> restricted_js!
    monkeypatch.setattr(sandbox_mod, "_probe_bwrap_usable", lambda _bin: False)
    assert sandbox_mod.sandbox_backend() == "restricted_js"

    monkeypatch.setattr(sandbox_mod.shutil, "which", lambda _name: None)
    assert sandbox_mod.sandbox_backend() == "restricted_js"

    monkeypatch.setattr(sandbox_mod.sys, "platform", "win32")
    assert sandbox_mod.sandbox_backend() == "restricted_js"

    # 2. Fail-closed PiRuntime.start() when OS sandbox is unavailable (restricted_js)
    ws = tmp_path / "ws"
    sessions = tmp_path / "control" / "sessions"
    ws.mkdir(parents=True)
    sessions.mkdir(parents=True)
    ext = tmp_path / "syke-tools.mjs"
    ext.write_text("export default () => {};\n", encoding="utf-8")

    captured: dict[str, Any] = {}

    class _FakeProc:
        def __init__(self) -> None:
            self.stdin = io.StringIO()
            self.stdout = io.StringIO("")
            self.stderr = io.StringIO("")
            self.pid = 9999

        def poll(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            _ = timeout
            return 0

        def terminate(self) -> None:
            return None

    monkeypatch.setattr(pi_client, "resolve_pi_binary", lambda: "/fake/pi")
    monkeypatch.setattr(
        pi_client,
        "resolve_pi_launch_binding",
        lambda _m=None: pi_client.PiLaunchBinding(provider="openai", model="gpt-5.4"),
    )
    monkeypatch.setattr(
        pi_client,
        "configure_pi_workspace",
        lambda *a, **k: {"PI_CODING_AGENT_DIR": str(tmp_path / "pi-agent")},
    )
    monkeypatch.setattr(pi_install, "_install_pi_tool_extension", lambda: ext)
    monkeypatch.setattr(pi_client._pi_catalog, "_prepare_host_oauth_for_runtime", lambda _p: None)
    monkeypatch.setattr(
        pi_client.subprocess,
        "Popen",
        lambda cmd, **kwargs: (captured.update(cmd=cmd, env=kwargs["env"]), _FakeProc())[1],
    )
    # Even with SYKE_DISABLE_SANDBOX=1, remote_readonly=True MUST STILL fail closed!
    monkeypatch.setenv("SYKE_DISABLE_SANDBOX", "1")

    registry = ScopedIpcRegistry()
    ro_sock = tmp_path / "daemon-alice-ro.sock"
    priv_sock = tmp_path / "daemon-alice.sock"
    set_active_scoped_registry("alice", registry, ro_sock)
    try:
        rt = pi_client.PiRuntime(
            ws,
            sessions,
            remote_readonly=True,
            daemon_socket_path=priv_sock,  # legacy privileged path must be rewritten to RO!
            thinking_level="low",
            extra_env={"SYKE_ASK_HOP": "1", "SYKE_ASK_VISITED": "abcd" * 16},
        )
        rt.start()
        try:
            cmd = captured["cmd"]
            env = captured["env"]
            assert "--no-builtin-tools" in cmd
            assert "--no-extensions" in cmd
            assert "--extension" in cmd
            assert cmd[cmd.index("--thinking") + 1] == "low"
            assert env["SYKE_SANDBOX_BACKEND"] == "restricted_js"
            assert env["SYKE_TOOL_READONLY"] == "1"
            assert env["SYKE_DAEMON_RO_SOCKET"] == str(ro_sock)
            assert env["SYKE_USER"] == "alice"
            assert env["SYKE_IPC_TOKEN"]
            tok_entry = registry.verify(env["SYKE_IPC_TOKEN"])
            assert tok_entry is not None
            assert tok_entry.scopes == REMOTE_READONLY_SCOPES
            assert tok_entry.hop_count == 1
            assert tok_entry.visited_pubkeys == ("abcd" * 16,)
            issued_tok = env["SYKE_IPC_TOKEN"]
        finally:
            rt.stop()
        # Token must be revoked on stop()
        assert registry.verify(issued_tok) is None
    finally:
        set_active_scoped_registry("alice", None)


def test_pi_tools_mjs_syntax_and_restricted_js_fail_closed_node_execution(
    tmp_path: Path,
) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node binary not available on PATH")

    pi_tools_src = Path(__file__).resolve().parents[1] / "syke" / "runtime" / "pi_tools.mjs"
    check = subprocess.run([node, "--check", str(pi_tools_src)], capture_output=True, text=True)
    assert check.returncode == 0, check.stderr

    # Build a lightweight mock @earendil-works/pi-coding-agent package so we can execute
    # pi_tools.mjs directly under Node without needing ~/.syke/pi installed.
    pkg_dir = tmp_path / "node_modules" / "@earendil-works" / "pi-coding-agent"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "package.json").write_text(
        json.dumps(
            {"name": "@earendil-works/pi-coding-agent", "type": "module", "main": "index.mjs"}
        ),
        encoding="utf-8",
    )
    (pkg_dir / "index.mjs").write_text(
        """
export function createReadTool(cwd, opts) { return { name: "read", cwd, operations: opts.operations }; }
export function createBashTool(cwd, opts) { return { name: "bash", cwd, opts }; }
export function createEditTool(cwd, opts) { return { name: "edit", cwd, operations: opts.operations }; }
export function createWriteTool(cwd, opts) { return { name: "write", cwd, operations: opts.operations }; }
""",
        encoding="utf-8",
    )
    shutil.copy2(pi_tools_src, tmp_path / "pi_tools.mjs")

    fake_home = tmp_path / "home"
    ws = tmp_path / "ws"
    (fake_home / ".codex").mkdir(parents=True)
    (fake_home / ".claude").mkdir(parents=True)
    (fake_home / ".kube").mkdir(parents=True)
    (fake_home / ".docker").mkdir(parents=True)
    (fake_home / ".config" / "gh-work").mkdir(parents=True)
    (fake_home / ".config" / "syke").mkdir(parents=True)
    ws.mkdir(parents=True)

    (ws / "child_env.py").write_text("ALLOWED=1\n", encoding="utf-8")
    (ws / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (ws / ".env.local").write_text("SECRET=2\n", encoding="utf-8")
    (ws / "env_symlink.txt").symlink_to(ws / ".env")
    (fake_home / ".codex" / "auth.json").write_text("secret\n", encoding="utf-8")
    (fake_home / ".codex" / "config.toml").write_text("ok=1\n", encoding="utf-8")
    (fake_home / ".claude" / ".credentials.json").write_text("secret\n", encoding="utf-8")
    (fake_home / ".claude" / "settings-custom.json").write_text("secret\n", encoding="utf-8")
    (fake_home / ".claude.json").write_text("secret\n", encoding="utf-8")
    (fake_home / ".claude" / "projects" / "demo").mkdir(parents=True)
    (fake_home / ".claude" / "projects" / "demo" / "s.jsonl").write_text("ok\n", encoding="utf-8")
    (fake_home / ".kube" / "config").write_text("secret\n", encoding="utf-8")
    (fake_home / ".docker" / "config.json").write_text("secret\n", encoding="utf-8")
    (fake_home / ".npmrc").write_text("secret\n", encoding="utf-8")
    (fake_home / ".pypirc").write_text("secret\n", encoding="utf-8")
    (fake_home / ".config" / "gh-work" / "hosts.yml").write_text("secret\n", encoding="utf-8")
    (fake_home / ".config" / "syke" / "daemon-alice.sock").write_text("sock\n", encoding="utf-8")

    harness = tmp_path / "test_harness.mjs"
    harness.write_text(
        """
import registerSykeTools from "./pi_tools.mjs";

const tools = [];
registerSykeTools({ registerTool: (t) => tools.push(t) });
const readTool = tools.find((t) => t.name === "read");

const checks = JSON.parse(process.env.TEST_FILES);
const results = {};
for (const [label, filePath] of Object.entries(checks)) {
  try {
    const buf = await readTool.operations.readFile(filePath);
    results[label] = { ok: true, text: buf.toString("utf8") };
  } catch (err) {
    results[label] = { ok: false, error: String(err.message || err) };
  }
}
process.stdout.write(JSON.stringify({
  toolNames: tools.map((t) => t.name),
  results,
}));
""",
        encoding="utf-8",
    )

    test_files = {
        "child_env_py": str(ws / "child_env.py"),
        "codex_config": str(fake_home / ".codex" / "config.toml"),
        "dotenv": str(ws / ".env"),
        "dotenv_local": str(ws / ".env.local"),
        "dotenv_symlink": str(ws / "env_symlink.txt"),
        "codex_auth": str(fake_home / ".codex" / "auth.json"),
        "claude_creds": str(fake_home / ".claude" / ".credentials.json"),
        "claude_settings_custom": str(fake_home / ".claude" / "settings-custom.json"),
        "claude_root_json": str(fake_home / ".claude.json"),
        "claude_project": str(fake_home / ".claude" / "projects" / "demo" / "s.jsonl"),
        "kube": str(fake_home / ".kube" / "config"),
        "docker": str(fake_home / ".docker" / "config.json"),
        "npmrc": str(fake_home / ".npmrc"),
        "pypirc": str(fake_home / ".pypirc"),
        "gh_work": str(fake_home / ".config" / "gh-work" / "hosts.yml"),
        "priv_sock": str(fake_home / ".config" / "syke" / "daemon-alice.sock"),
    }

    for backend_env in ("restricted_js", "bogus_unknown_backend"):
        run = subprocess.run(
            [node, str(harness)],
            cwd=ws,
            env={
                "HOME": str(fake_home),
                "PATH": os.environ.get("PATH", ""),
                "SYKE_SANDBOX_BACKEND": backend_env,
                "TEST_FILES": json.dumps(test_files),
            },
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert run.returncode == 0, run.stderr
        payload = json.loads(run.stdout)
        # Fail-closed: ONLY `read` is registered — NO bash, NO write, NO edit!
        assert payload["toolNames"] == ["read"]
        assert payload["results"]["child_env_py"] == {"ok": True, "text": "ALLOWED=1\n"}
        assert payload["results"]["codex_config"] == {"ok": True, "text": "ok=1\n"}
        assert payload["results"]["claude_project"] == {"ok": True, "text": "ok\n"}
        for blocked in (
            "dotenv",
            "dotenv_local",
            "dotenv_symlink",
            "codex_auth",
            "claude_creds",
            "claude_settings_custom",
            "claude_root_json",
            "kube",
            "docker",
            "npmrc",
            "pypirc",
            "gh_work",
            "priv_sock",
        ):
            assert payload["results"][blocked]["ok"] is False, (
                f"restricted_js failed to block {blocked}"
            )


def test_child_env_prepends_syke_and_python_bin_dirs_cross_platform(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("PATH", "/usr/bin" + os.pathsep + "/bin")

    env = child_env.build_child_process_env()
    parts = env["PATH"].split(os.pathsep)

    py_bin = str(Path(sys.executable).resolve().parent)
    local_bin = str(fake_home / ".local" / "bin")
    syke_bin = str(fake_home / ".syke" / "bin")

    assert parts[:3] == [py_bin, local_bin, syke_bin]
    assert "/usr/bin" in parts
    assert "/bin" in parts

    # Deduplication preserves order without duplicates
    dup_path = os.pathsep.join([local_bin, "/usr/bin", syke_bin, "/usr/bin"])
    deduped = child_env.augmented_child_path(dup_path).split(os.pathsep)
    assert deduped == [py_bin, local_bin, syke_bin, "/usr/bin"]

    # Works even when service manager passes empty PATH
    minimal = child_env.augmented_child_path("").split(os.pathsep)
    assert minimal == [py_bin, local_bin, syke_bin]


def test_pi_catalog_mtime_cache_avoids_repeated_node_spawns(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pi_catalog.invalidate_pi_catalog_cache()
    agent_dir = tmp_path / "pi-agent"
    agent_dir.mkdir()
    models_store = agent_dir / "models-store.json"
    models_json = agent_dir / "models.json"
    models_store.write_text('{"v":1}', encoding="utf-8")
    models_json.write_text('{"providers":{}}', encoding="utf-8")

    monkeypatch.setenv("SYKE_PI_AGENT_DIR", str(agent_dir))
    monkeypatch.setattr(pi_install, "PI_PACKAGE_ROOT", tmp_path)
    monkeypatch.setattr(pi_install, "PI_LOCAL_PREFIX", tmp_path)

    call_count = 0

    def _fake_node_script(_script: str) -> subprocess.CompletedProcess[str]:
        nonlocal call_count
        call_count += 1
        payload = [
            {
                "id": "openai",
                "models": [f"gpt-5.{call_count}"],
                "availableModels": [f"gpt-5.{call_count}"],
                "defaultModel": f"gpt-5.{call_count}",
                "oauth": False,
                "oauthName": None,
                "requiresBaseUrl": False,
            }
        ]
        return subprocess.CompletedProcess(["node"], 0, json.dumps(payload), "")

    monkeypatch.setattr(pi_catalog, "_run_pi_node_script", _fake_node_script)
    try:
        first = pi_catalog._load_pi_catalog()
        second = pi_catalog._load_pi_catalog()
        assert call_count == 1
        assert first == second
        assert first[0].models == ("gpt-5.1",)

        # Updating models-store.json invalidates the cache
        models_store.write_text('{"v":2,"updated":true}', encoding="utf-8")
        st = models_store.stat()
        os.utime(models_store, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        third = pi_catalog._load_pi_catalog()
        assert call_count == 2
        assert third[0].models == ("gpt-5.2",)

        # Updating models.json invalidates the cache
        models_json.write_text('{"providers":{"openai":{}}}', encoding="utf-8")
        st2 = models_json.stat()
        os.utime(models_json, ns=(st2.st_atime_ns, st2.st_mtime_ns + 1_000_000))
        fourth = pi_catalog._load_pi_catalog()
        assert call_count == 3
        assert fourth[0].models == ("gpt-5.3",)

        # Explicit invalidation helper forces refresh
        pi_catalog.invalidate_pi_catalog_cache()
        fifth = pi_catalog._load_pi_catalog()
        assert call_count == 4
        assert fifth[0].models == ("gpt-5.4",)
    finally:
        pi_catalog.invalidate_pi_catalog_cache()


def test_ask_thinking_level_config_and_pi_runtime_fast_startup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 1. [ask] thinking_level defaults to heavy ("high"), reads config.toml, respects env override
    monkeypatch.delenv("SYKE_ASK_THINKING_LEVEL", raising=False)
    missing_cfg = tmp_path / "missing.toml"
    assert config_mod._read_ask_thinking_level(missing_cfg) == "high"
    assert config_mod.SYNC_THINKING_LEVEL in config_mod.THINKING_LEVELS

    toml_cfg = tmp_path / "config.toml"
    toml_cfg.write_text('[ask]\nthinking_level = "low"\n', encoding="utf-8")
    assert config_mod._read_ask_thinking_level(toml_cfg) == "low"

    toml_cfg.write_text('[ask]\nthinking_level = "bogus"\n', encoding="utf-8")
    assert config_mod._read_ask_thinking_level(toml_cfg) == "high"

    monkeypatch.setenv("SYKE_ASK_THINKING_LEVEL", "minimal")
    assert config_mod._read_ask_thinking_level(toml_cfg) == "minimal"

    # 2. PiRuntime avoids duplicate catalog resolution in __init__ + start() AND uses fast readiness
    ws = tmp_path / "ws"
    sessions = tmp_path / "control" / "sessions"
    ws.mkdir(parents=True)
    sessions.mkdir(parents=True)

    resolve_calls = 0

    def _resolve(_model: str | None = None) -> pi_client.PiLaunchBinding:
        nonlocal resolve_calls
        resolve_calls += 1
        return pi_client.PiLaunchBinding(provider="openai", model="gpt-5.4")

    # Fast real subprocess shim that responds to get_state, set_thinking_level, prompt, stats
    shim = tmp_path / "fast_pi.py"
    shim.write_text(
        """import json, sys
for line in sys.stdin:
    cmd = json.loads(line)
    t = cmd.get("type")
    if t == "get_state":
        sys.stdout.write(json.dumps({"type": "response", "id": cmd.get("id"), "success": True, "data": {}}) + "\\n")
        sys.stdout.flush()
    elif t == "set_thinking_level":
        sys.stdout.write(json.dumps({"type": "response", "id": cmd.get("id"), "success": True, "data": {"level": cmd.get("level")}}) + "\\n")
        sys.stdout.flush()
    elif t == "get_session_stats":
        sys.stdout.write(json.dumps({"type": "response", "id": cmd.get("id"), "success": True, "data": {"assistantMessages": 1}}) + "\\n")
        sys.stdout.flush()
    elif t == "prompt":
        sys.stdout.write(json.dumps({"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}}) + "\\n")
        sys.stdout.write(json.dumps({"type": "agent_settled"}) + "\\n")
        sys.stdout.flush()
""",
        encoding="utf-8",
    )
    shim_launcher = tmp_path / "fast_pi_bin.sh"
    shim_launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{shim}"\n', encoding="utf-8")
    shim_launcher.chmod(0o755)

    monkeypatch.setattr(pi_client, "resolve_pi_launch_binding", _resolve)
    monkeypatch.setattr(pi_client, "resolve_pi_binary", lambda: str(shim_launcher))
    monkeypatch.setattr(
        pi_client,
        "configure_pi_workspace",
        lambda *a, **k: {"PI_CODING_AGENT_DIR": str(tmp_path / "pi-agent")},
    )
    monkeypatch.setattr(pi_client._pi_catalog, "_prepare_host_oauth_for_runtime", lambda _p: None)
    monkeypatch.setenv("SYKE_DISABLE_SANDBOX", "1")

    rt = pi_client.PiRuntime(ws, sessions, thinking_level="high")
    assert resolve_calls == 1
    t0 = time.monotonic()
    rt.start()
    elapsed = time.monotonic() - t0
    try:
        assert resolve_calls == 1  # No duplicate catalog resolution in start()!
        assert elapsed < 0.75  # Fast polling readiness beats hardcoded 1.0s sleep!
        assert rt.is_alive
        assert rt._active_thinking_level == "high"
        # Optional per-prompt thinking switch calls Pi native set_thinking_level and restores
        switched_levels: list[str] = []
        orig_set = rt.set_thinking_level

        def _spy_set(level: str, *, timeout: float = 10.0) -> dict[str, Any]:
            switched_levels.append(level)
            return orig_set(level, timeout=timeout)

        monkeypatch.setattr(rt, "set_thinking_level", _spy_set)
        res = rt.prompt("hello", thinking_level="low", timeout=5.0)
        assert res.status == "completed"
        assert switched_levels == ["low", "high"]
        assert rt._active_thinking_level == "high"
    finally:
        rt.stop()


# ---------------------------------------------------------------------------
# Regression tests: RPC stream EOF, sandbox hardening, restricted IPC, worker tokens
# ---------------------------------------------------------------------------


def test_rpc_stream_eof_does_not_deadlock_and_abort_cancel_skips_retries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import threading

    from syke.llm.pi_rpc import RpcEventStream

    # 1. EOF without agent_settled wakes wait() immediately instead of deadlocking!
    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "r", encoding="utf-8")
    writer = os.fdopen(w_fd, "w", encoding="utf-8")
    stream = RpcEventStream(reader)
    stream.start()

    def _close_early() -> None:
        time.sleep(0.05)
        writer.write(json.dumps({"type": "agent_end", "messages": []}) + "\n")
        writer.flush()
        writer.close()

    closer = threading.Thread(target=_close_early, daemon=True)
    closer.start()
    try:
        t0 = time.monotonic()
        settled = stream.wait(timeout=30.0)
        elapsed = time.monotonic() - t0
        assert settled is False
        assert elapsed < 2.0, f"RpcEventStream.wait() hung on EOF ({elapsed:.2f}s)"
        assert stream.closed is True
        assert stream.error is not None
    finally:
        closer.join(timeout=1.0)
        reader.close()

    # 2. Thread-safe PiRuntime.abort() wakes prompt() and sends {"type": "abort"}
    ws = tmp_path / "ws"
    sessions = tmp_path / "control" / "sessions"
    ws.mkdir(parents=True)
    sessions.mkdir(parents=True)
    monkeypatch.setattr(
        pi_client,
        "resolve_pi_launch_binding",
        lambda _m=None: pi_client.PiLaunchBinding(provider="openai", model="gpt-5.4"),
    )

    r2_fd, w2_fd = os.pipe()
    r2 = os.fdopen(r2_fd, "r", encoding="utf-8")
    w2 = os.fdopen(w2_fd, "w", encoding="utf-8")
    rt = pi_client.PiRuntime(ws, sessions)
    stdin_buf = io.StringIO()

    class _AliveProc:
        def __init__(self) -> None:
            self.stdin = stdin_buf
            self.pid = 7777
            self._alive = True

        def poll(self) -> int | None:
            return None if self._alive else 0

        def wait(self, timeout: float | None = None) -> int:
            _ = timeout
            self._alive = False
            return 0

        def terminate(self) -> None:
            self._alive = False

    rt._process = _AliveProc()  # type: ignore[assignment]
    rt._stream = RpcEventStream(r2)
    rt._stream.start()

    def _abort_soon() -> None:
        time.sleep(0.15)
        rt.abort()

    aborter = threading.Thread(target=_abort_soon, daemon=True)
    aborter.start()
    try:
        t0 = time.monotonic()
        res = rt.prompt("long prompt", timeout=30.0)
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0
        assert res.status == "canceled"
        assert res.error == "canceled"
    finally:
        aborter.join(timeout=1.0)
        w2.close()
        r2.close()

    # 3. prompt(..., cancel_event=ev) skips PROVIDER_ERROR_RETRY_PROMPT when canceled!
    rt2 = pi_client.PiRuntime(ws, sessions)
    rt2._process = _AliveProc()  # type: ignore[assignment]
    cancel_ev = threading.Event()
    sent_messages: list[dict[str, Any]] = []

    class _ProviderErrStream:
        def __init__(self) -> None:
            self.events: list[dict[str, Any]] = []
            self.error: str | None = None

        def set_callback(self, _cb: Any) -> None:
            return None

        def reset(self) -> None:
            return None

        def rearm(self) -> None:
            return None

        def wait(self, timeout: float | None = None, *, cancel_event: Any = None) -> bool:
            _ = timeout, cancel_event
            # Cancel fires right as the provider error arrives.
            cancel_ev.set()
            return True

        def get_assistant_error(self) -> str:
            return "500 upstream error"

        def get_output(self) -> str:
            return ""

        def get_thinking_chunks(self) -> list[str]:
            return []

        def get_tool_invocations(self) -> list[dict[str, Any]]:
            return []

        def get_usage(self) -> dict[str, Any]:
            return {
                "input_tokens": None,
                "output_tokens": None,
                "cache_read_tokens": None,
                "cache_write_tokens": None,
                "cost_usd": None,
            }

        def get_message_metadata(self) -> dict[str, str | None]:
            return {
                "provider": "openai",
                "model": "gpt-5.4",
                "response_id": None,
                "stop_reason": "error",
            }

    rt2._stream = _ProviderErrStream()  # type: ignore[assignment]
    monkeypatch.setattr(rt2, "_send", lambda msg: sent_messages.append(msg))
    monkeypatch.setattr(
        rt2,
        "get_session_stats",
        lambda timeout=10.0: (_ for _ in ()).throw(
            AssertionError("must not query stats on cancel")
        ),
    )
    res2 = rt2.prompt("hello", timeout=60.0, cancel_event=cancel_ev)
    assert res2.status == "canceled"
    assert [m.get("message") for m in sent_messages if m.get("type") == "prompt"] == ["hello"]


def test_bwrap_args_and_restricted_js_hardening_in_node(tmp_path: Path) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node binary not available on PATH")

    pi_tools_src = Path(__file__).resolve().parents[1] / "syke" / "runtime" / "pi_tools.mjs"
    pkg_dir = tmp_path / "node_modules" / "@earendil-works" / "pi-coding-agent"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "package.json").write_text(
        json.dumps(
            {"name": "@earendil-works/pi-coding-agent", "type": "module", "main": "index.mjs"}
        ),
        encoding="utf-8",
    )
    (pkg_dir / "index.mjs").write_text(
        """
export function createReadTool(cwd, opts) { return { name: "read", cwd, operations: opts.operations }; }
export function createBashTool(cwd, opts) { return { name: "bash", cwd, opts }; }
export function createEditTool(cwd, opts) { return { name: "edit", cwd, operations: opts.operations }; }
export function createWriteTool(cwd, opts) { return { name: "write", cwd, operations: opts.operations }; }
""",
        encoding="utf-8",
    )
    shutil.copy2(pi_tools_src, tmp_path / "pi_tools.mjs")

    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ctrl = tmp_path / "control"
    rt_dir = ctrl / "runtime"
    xdg_dir = tmp_path / "xdg"
    real_ssh = tmp_path / "real_ssh"
    (home / ".syke").mkdir(parents=True, exist_ok=True)
    (home / ".config" / "syke").mkdir(parents=True, exist_ok=True)
    (home / ".syke" / "network").mkdir(parents=True, exist_ok=True)
    (home / ".syke" / "network" / "device.nsec").write_text("secret\n", encoding="utf-8")
    real_ssh.mkdir(parents=True)
    (real_ssh / "id_rsa").write_text("PRIVATE KEY\n", encoding="utf-8")
    (home / ".ssh").symlink_to(real_ssh)
    (home / ".syke" / ".env").write_text("A=1\n", encoding="utf-8")
    (home / ".syke" / ".env.prod").write_text("B=2\n", encoding="utf-8")
    (home / ".syke" / ".envrc").write_text("C=3\n", encoding="utf-8")
    ws.mkdir(parents=True)
    (ws / ".env").write_text("W1=1\n", encoding="utf-8")
    (ws / ".env.local").write_text("W2=2\n", encoding="utf-8")
    (ws / ".envrc").write_text("W3=3\n", encoding="utf-8")
    (ws / "syke.db").write_text("sqlite\n", encoding="utf-8")
    (ws / "escape_link.txt").symlink_to(home / "outside.txt")
    (ctrl / "records").mkdir(parents=True)
    (xdg_dir / "syke").mkdir(parents=True)
    uid_ipc = Path(os.path.realpath(os.environ.get("TMPDIR") or "/tmp")) / f"syke-uid-{os.getuid()}"
    # Do not modify system tmpdir if already present; only verify XDG_RUNTIME_DIR/syke explicitly.
    _ = uid_ipc
    ro_sock = home / ".config" / "syke" / "daemon-alice-ro.sock"

    script = tmp_path / "check_all.mjs"
    script.write_text(
        """
import fs from "node:fs";
import path from "node:path";
import registerSykeTools, {
  assertPathAllowed,
  assertWritePathAllowed,
  buildBwrapArgs,
} from "./pi_tools.mjs";

const cfg = JSON.parse(process.env.CFG);

// 1. bwrap args verification
const bwrapEnv = {
  HOME: cfg.home,
  XDG_RUNTIME_DIR: cfg.xdg,
  SYKE_SANDBOX_WORKSPACE: cfg.ws,
  SYKE_SANDBOX_RUNTIME: cfg.missingRuntime, // does not exist yet -> must mount --tmpfs /tmp!
  SYKE_DAEMON_RO_SOCKET: cfg.roSock,
};
const argsBeforeSock = buildBwrapArgs({ readOnly: false, env: bwrapEnv });
fs.writeFileSync(cfg.roSock, "");
const argsAfterSock = buildBwrapArgs({ readOnly: false, env: bwrapEnv });

// 2. darwin case-insensitive checks
const darwinEnv = { HOME: cfg.home };
const darwinCases = {
  upperSsh: path.join(cfg.home, ".SSH", "id_rsa"),
  upperSyke: path.join(cfg.home, ".SYKE", "network", "device.nsec"),
  upperEnv: path.join(cfg.ws, ".ENV"),
  envrc: path.join(cfg.ws, ".ENVRC"),
  upperSock: path.join(cfg.home, ".config", "SYKE", "DAEMON-ALICE.SOCK"),
};
const darwinBlocked = {};
for (const [k, p] of Object.entries(darwinCases)) {
  try {
    assertPathAllowed(p, darwinEnv, { platform: "darwin" });
    darwinBlocked[k] = false;
  } catch {
    darwinBlocked[k] = true;
  }
}

// 3. win32 NTFS bypass checks
const winEnv = {
  USERPROFILE: "C:\\\\Users\\\\alice",
  APPDATA: "C:\\\\Users\\\\alice\\\\AppData\\\\Roaming",
};
const winCases = {
  extPrefix: "\\\\\\\\?\\\\C:\\\\Users\\\\alice\\\\.ssh\\\\id_rsa",
  devPrefix: "\\\\\\\\.\\\\C:\\\\Users\\\\alice\\\\.env",
  adsEnv: "C:\\\\Users\\\\alice\\\\.env::$DATA",
  adsStream: "C:\\\\Users\\\\alice\\\\ws\\\\note.txt:secret",
  trailingDot: "C:\\\\Users\\\\alice\\\\.env.",
  trailingSpaceDir: "C:\\\\Users\\\\alice\\\\.ssh \\\\id_rsa",
  upperSsh: "C:\\\\Users\\\\alice\\\\.SSH\\\\id_rsa",
  ghCliAppData: "C:\\\\Users\\\\alice\\\\AppData\\\\Roaming\\\\GitHub CLI\\\\hosts.yml",
};
const winBlocked = {};
for (const [k, p] of Object.entries(winCases)) {
  try {
    assertPathAllowed(p, winEnv, { platform: "win32" });
    winBlocked[k] = false;
  } catch {
    winBlocked[k] = true;
  }
}

// 4. restricted_js local write/edit jail vs readOnly=true
fs.mkdirSync(cfg.runtimeDir, { recursive: true });
process.env.HOME = cfg.home;
process.env.SYKE_SANDBOX_BACKEND = "restricted_js";
process.env.SYKE_SANDBOX_WORKSPACE = cfg.ws;
process.env.SYKE_SANDBOX_RUNTIME = cfg.runtimeDir;
delete process.env.SYKE_TOOL_READONLY;

const rwTools = [];
registerSykeTools({ registerTool: (t) => rwTools.push(t) });
const writeTool = rwTools.find((t) => t.name === "write");
const okWritePath = path.join(cfg.ws, "allowed_note.md");
await writeTool.operations.writeFile(okWritePath, "hello");
const okWriteContent = fs.readFileSync(okWritePath, "utf8");

const writeBlocked = {};
for (const [k, p] of Object.entries({
  outsideHome: path.join(cfg.home, "escaped.txt"),
  dotenv: path.join(cfg.ws, ".env"),
  envrc: path.join(cfg.ws, ".envrc"),
  sykeDb: path.join(cfg.ws, "syke.db"),
  controlRecord: path.join(cfg.ctrl, "records", "evil.json"),
  symlinkEscape: path.join(cfg.ws, "escape_link.txt"),
})) {
  try {
    await writeTool.operations.writeFile(p, "nope");
    writeBlocked[k] = false;
  } catch {
    writeBlocked[k] = true;
  }
}

process.env.SYKE_TOOL_READONLY = "1";
const roTools = [];
registerSykeTools({ registerTool: (t) => roTools.push(t) });

process.stdout.write(JSON.stringify({
  argsBeforeSock,
  argsAfterSock,
  darwinBlocked,
  winBlocked,
  rwToolNames: rwTools.map((t) => t.name),
  roToolNames: roTools.map((t) => t.name),
  okWriteContent,
  writeBlocked,
}));
""",
        encoding="utf-8",
    )

    run = subprocess.run(
        [node, str(script)],
        cwd=ws,
        env={
            "HOME": str(home),
            "PATH": os.environ.get("PATH", ""),
            "CFG": json.dumps(
                {
                    "home": str(home),
                    "ws": str(ws),
                    "ctrl": str(ctrl),
                    "runtimeDir": str(rt_dir),
                    "missingRuntime": str(tmp_path / "does_not_exist_runtime"),
                    "xdg": str(xdg_dir),
                    "roSock": str(ro_sock),
                }
            ),
        },
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    data = json.loads(run.stdout)

    args_before = data["argsBeforeSock"]
    args_after = data["argsAfterSock"]
    # --unshare-pid & --unshare-ipc MUST precede --proc
    assert args_before.index("--unshare-pid") < args_before.index("--proc")
    assert args_before.index("--unshare-ipc") < args_before.index("--proc")
    # Missing runtimeRoot in rw mode gets --tmpfs /tmp
    assert "--tmpfs" in args_before and "/tmp" in args_before
    # XDG_RUNTIME_DIR/syke masked with --tmpfs
    assert str(xdg_dir / "syke") in args_before
    # Symlinked ~/.ssh directory AND its real target masked with --tmpfs (NOT /dev/null!)
    tmpfs_targets = [args_before[i + 1] for i, v in enumerate(args_before) if v == "--tmpfs"]
    assert str(home / ".ssh") in tmpfs_targets
    assert str(real_ssh.resolve()) in tmpfs_targets
    # .env, .env.*, .envrc masked in both ~/.syke and workspace
    ro_null_targets = [
        args_before[i + 2]
        for i in range(len(args_before) - 2)
        if args_before[i] == "--ro-bind" and args_before[i + 1] == "/dev/null"
    ]
    for env_path in (
        home / ".syke" / ".env",
        home / ".syke" / ".env.prod",
        home / ".syke" / ".envrc",
        ws / ".env",
        ws / ".env.local",
        ws / ".envrc",
    ):
        assert str(env_path) in ro_null_targets
    # Dynamic roSocket appears on subsequent buildBwrapArgs call after socket is created
    assert str(ro_sock) not in args_before
    assert str(ro_sock) in args_after

    # Case-variant darwin blocks & Win32 NTFS blocks
    assert all(data["darwinBlocked"].values()), data["darwinBlocked"]
    assert all(data["winBlocked"].values()), data["winBlocked"]

    # restricted_js rw exposes jailed read/edit/write (NO bash!); ro exposes ONLY read!
    assert data["rwToolNames"] == ["read", "edit", "write"]
    assert data["roToolNames"] == ["read"]
    assert data["okWriteContent"] == "hello"
    assert all(data["writeBlocked"].values()), data["writeBlocked"]


def test_sandbox_disable_strict_parsing_and_windows_ipc_gating(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from types import SimpleNamespace

    from syke.llm import pi_runtime

    # SYKE_DISABLE_SANDBOX="0" or "false" MUST NOT disable sandboxing!
    monkeypatch.setattr(sandbox_mod, "sandbox_backend", lambda: "restricted_js")
    for non_disable in ("", "0", "false", "False", "no", "off"):
        monkeypatch.setenv("SYKE_DISABLE_SANDBOX", non_disable)
        assert sandbox_mod.is_sandbox_disabled() is False
        assert sandbox_mod.sandbox_enabled() is True

    for do_disable in ("1", "true", "TRUE", "yes", " YES "):
        monkeypatch.setenv("SYKE_DISABLE_SANDBOX", do_disable)
        assert sandbox_mod.is_sandbox_disabled() is True
        assert sandbox_mod.sandbox_enabled() is False

    # Windows gating: when _ThreadingUnixStreamServer is None (even if AF_UNIX exists),
    # daemon_ipc_status reports supported=False and pi_runtime.run_ask falls back to pi_ask!
    monkeypatch.setattr(ipc_mod, "_ThreadingUnixStreamServer", None)
    status = daemon_ipc_status("alice")
    assert status["supported"] is False
    assert status["ok"] is False

    pi_ask_called: list[str] = []
    monkeypatch.setattr(
        "syke.llm.backends.pi_ask.pi_ask",
        lambda _db, _u, q, **_kw: (
            pi_ask_called.append(q) or "direct-win-answer",
            {"backend": "pi"},
        ),
    )
    ans, meta = pi_runtime.run_ask(
        SimpleNamespace(db_path=str(tmp_path / "syke.db")),  # type: ignore[arg-type]
        "alice",
        "hello from windows",
    )
    assert ans == "direct-win-answer"
    assert meta["backend"] == "pi"
    assert pi_ask_called == ["hello from windows"]


def test_restricted_ipc_page_save_symlink_outside_home_remote_error_and_dos_guards(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import threading

    home = tmp_path / "home"
    outside = tmp_path / "outside"
    home.mkdir(parents=True, exist_ok=True)
    outside.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(ipc_mod, "IPC_DIR", tmp_path / "ipc")
    monkeypatch.setenv("SYKE_CONTROL_ROOT", str(tmp_path / "control"))
    if not _unix_socket_bind_is_available(ro_socket_path_for_user("bind-probe")):
        pytest.skip("Unix domain sockets unavailable")

    real_html = home / "real.html"
    real_html.write_text("<html><body>ok</body></html>", encoding="utf-8")
    sym_html = home / "sym.html"
    sym_html.symlink_to(real_html)
    outside_html = outside / "outside.html"
    outside_html.write_text("<html><body>outside</body></html>", encoding="utf-8")

    daemon = SykeDaemon("alice")
    daemon._start_ipc_server()
    try:
        assert daemon._ro_ipc_server is not None
        with daemon.scoped_ipc_token(scopes=AMBIENT_SANDBOX_SCOPES) as tok:
            monkeypatch.setenv("SYKE_DAEMON_RO_SOCKET", str(daemon._ro_ipc_server.socket_path))
            monkeypatch.setenv("SYKE_IPC_TOKEN", tok)

            # 1. Symlinked HTML entrypoint rejected as DaemonIpcRemoteError
            with pytest.raises(DaemonIpcRemoteError, match="symlinked HTML entrypoint"):
                daemon_page_save("alice", path=str(sym_html))

            # 2. File outside $HOME rejected over restricted IPC as DaemonIpcRemoteError
            with pytest.raises(DaemonIpcRemoteError, match="outside home directory"):
                daemon_page_save("alice", path=str(outside_html))

            # 3. Missing daemon raises plain DaemonIpcUnavailable (NOT DaemonIpcRemoteError!)
            with pytest.raises(DaemonIpcUnavailable) as missing_exc:
                ipc_mod._send_scoped_ipc_request(
                    "alice",
                    {"type": "peer_list"},
                    expected_type="peer_list",
                    timeout=1.0,
                    socket_path=tmp_path / "nope.sock",
                )
            assert not isinstance(missing_exc.value, DaemonIpcRemoteError)

            # 4. Restricted record_admit rejects share=True, >64 KiB text, >64 char topic
            with pytest.raises(DaemonIpcRemoteError, match="share=True is forbidden"):
                daemon_record_admit("alice", text="hi", share=True)
            with pytest.raises(DaemonIpcRemoteError, match="64 KiB"):
                daemon_record_admit("alice", text="x" * (65 * 1024), share=False)
            with pytest.raises(DaemonIpcRemoteError, match="64 character"):
                daemon_record_admit("alice", text="ok", share=False, topic="t" * 65)

            # 5. Restricted page_remove rejects delete_remote=True
            with pytest.raises(DaemonIpcRemoteError, match="delete_remote=True is forbidden"):
                daemon_page_remove("alice", page_id="abc", delete_remote=True)

            # 6. Oversized (>256 KiB) and unterminated lines rejected cleanly
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(3.0)
                s.connect(str(daemon._ro_ipc_server.socket_path))
                s.sendall(b"{" + (b"a" * (ipc_mod.IPC_MAX_REQUEST_BYTES + 16)) + b"\n")
                resp = json.loads(s.makefile("r", encoding="utf-8").readline())
                assert resp["type"] == "error"
                assert "exceeded" in resp["error"]

            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(3.0)
                s.connect(str(daemon._ro_ipc_server.socket_path))
                s.sendall(b'{"protocol":1,"user_id":"alice","type":"peer_list"}')
                s.shutdown(socket.SHUT_WR)
                resp2 = json.loads(s.makefile("r", encoding="utf-8").readline())
                assert resp2["type"] == "error"
                assert "newline-terminated" in resp2["error"]
    finally:
        daemon._stop_ipc_server()

    # 7. Restricted concurrency semaphore rejects excess concurrent connections
    gate = threading.Event()
    entered = threading.Event()
    reg = ScopedIpcRegistry()
    tok2 = reg.register(scopes=REMOTE_READONLY_SCOPES)

    def _slow_list() -> dict[str, Any]:
        entered.set()
        gate.wait(timeout=3.0)
        return {"ok": True, "peers": []}

    bounded_srv = DaemonIpcServer(
        "alice",
        allow_privileged=False,
        token_registry=reg,
        peer_list_handler=_slow_list,
        max_restricted_concurrency=1,
    )
    assert bounded_srv.start() is True
    try:
        t1 = threading.Thread(
            target=lambda: _raw_ipc_call(
                bounded_srv.socket_path,
                {
                    "protocol": IPC_PROTOCOL_VERSION,
                    "user_id": "alice",
                    "type": "peer_list",
                    "ipc_token": tok2,
                },
            ),
            daemon=True,
        )
        t1.start()
        assert entered.wait(timeout=2.0)
        resp_over = _raw_ipc_call(
            bounded_srv.socket_path,
            {
                "protocol": IPC_PROTOCOL_VERSION,
                "user_id": "alice",
                "type": "peer_list",
                "ipc_token": tok2,
            },
        )
        assert resp_over["type"] == "error"
        assert "concurrency limit" in resp_over["error"]
        gate.set()
        t1.join(timeout=2.0)
    finally:
        gate.set()
        bounded_srv.stop()


def test_ask_workers_scoped_token_lifecycle_and_child_env_keys(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(ipc_mod, "IPC_DIR", tmp_path / "ipc")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir(parents=True, exist_ok=True)
    if not _unix_socket_bind_is_available(ro_socket_path_for_user("bind-probe")):
        pytest.skip("Unix domain sockets unavailable")

    # child_env preserves SYKE_USER and Windows system/profile variables
    monkeypatch.setenv("SYKE_USER", "custom-alice")
    monkeypatch.setenv("USERPROFILE", "C:\\Users\\alice")
    monkeypatch.setenv("APPDATA", "C:\\Users\\alice\\AppData\\Roaming")
    built = child_env.build_child_process_env()
    assert built["SYKE_USER"] == "custom-alice"
    assert built["USERPROFILE"] == "C:\\Users\\alice"
    assert built["APPDATA"] == "C:\\Users\\alice\\AppData\\Roaming"

    # SykeDaemon._handle_ipc_ask mints scoped token for busy ask workers and revokes in finally
    syke_db = tmp_path / "syke.db"
    syke_db.write_text("", encoding="utf-8")
    monkeypatch.setattr("syke.config.user_syke_db_path", lambda _u: syke_db)

    daemon = SykeDaemon("custom-alice")
    daemon._start_ipc_server()
    observed: dict[str, Any] = {}
    try:
        assert daemon._ro_ipc_server is not None
        assert daemon._scoped_ipc_registry is not None

        class _CapturingWorkers:
            def ask(self, **kwargs: Any) -> tuple[str, dict[str, object]]:
                extra = kwargs.get("extra_env") or {}
                observed["extra_env"] = dict(extra)
                observed["verified_during_call"] = (
                    daemon._scoped_ipc_registry.verify(extra.get("SYKE_IPC_TOKEN")) is not None
                )
                return "worker-ok", {"backend": "pi"}

        daemon._ask_workers = _CapturingWorkers()  # type: ignore[assignment]
        daemon._runtime_lock.acquire()
        try:
            ans, _meta = daemon._handle_ipc_ask(str(syke_db), "busy question", None)
        finally:
            daemon._runtime_lock.release()

        assert ans == "worker-ok"
        assert observed["verified_during_call"] is True
        extra = observed["extra_env"]
        assert extra["SYKE_USER"] == "custom-alice"
        assert extra["SYKE_DAEMON_RO_SOCKET"] == str(daemon._ro_ipc_server.socket_path)
        assert extra["SYKE_IPC_TOKEN"]
        # Token MUST be revoked in finally!
        assert daemon._scoped_ipc_registry.verify(extra["SYKE_IPC_TOKEN"]) is None
    finally:
        daemon._stop_ipc_server()


def test_runtime_lifecycle_web_pair_token_and_ask_config_thinking_level(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging
    import urllib.error
    import urllib.request

    from click.testing import CliRunner

    from syke import config_file
    from syke import runtime as runtime_pkg
    from syke.daemon.web import SykeWebServer
    from syke.entrypoint import cli
    from syke.net.devices import ensure_owner_host_initialized
    from syke.net.keys import NetworkConfig, save_network_config

    # 1. start_pi_runtime stops a dead _runtime before replacing & accepts thinking_level
    ws = tmp_path / "ws"
    sessions = tmp_path / "control" / "sessions"
    ws.mkdir(parents=True)
    sessions.mkdir(parents=True)
    stopped_dead: list[bool] = []
    started_thinking: list[str | None] = []

    class _DeadRt:
        is_alive = False

        def stop(self) -> None:
            stopped_dead.append(True)

    class _NewRt:
        def __init__(self, **_kwargs: Any) -> None:
            self.thinking_level = _kwargs.get("thinking_level")
            self.is_alive = True

        def start(self, *, thinking_level: str | None = None) -> None:
            started_thinking.append(thinking_level or self.thinking_level)

        def stop(self) -> None:
            self.is_alive = False

    monkeypatch.setattr(runtime_pkg, "_runtime", _DeadRt())
    monkeypatch.setattr(runtime_pkg, "_runtime_key", ("old", "old", "old"))
    monkeypatch.setattr(
        pi_client,
        "resolve_pi_launch_binding",
        lambda _m=None: pi_client.PiLaunchBinding(provider="openai", model="gpt-5.4"),
    )
    monkeypatch.setattr(pi_client, "PiRuntime", _NewRt)
    try:
        rt = runtime_pkg.start_pi_runtime(ws, sessions, thinking_level="minimal")
        assert stopped_dead == [True]
        assert started_thinking == ["minimal"]
        assert rt.is_alive is True
    finally:
        runtime_pkg.stop_pi_runtime()

    # 2. SykeWebServer enforces per-boot random X-Syke-Pair-Token injected in HTML
    home = tmp_path / "webhome"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    ensure_owner_host_initialized(home=home)
    save_network_config(NetworkConfig(relay_url="http://127.0.0.1:9"), home=home)

    real_html_path = Path(__file__).resolve().parents[1] / "syke" / "runtime" / "web" / "index.html"
    real_html_text = real_html_path.read_text(encoding="utf-8")
    assert "iPhone" not in real_html_text
    assert "iPad" not in real_html_text
    assert "Scan QR on your Mac" not in real_html_text
    assert "X-Syke-Pair-Token" in real_html_text

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    web_srv = SykeWebServer("tester", port, real_html_path, pair_requires_session=False)
    assert web_srv.start() is True
    try:
        base = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(f"{base}/", timeout=3) as r_html:
            served = r_html.read().decode("utf-8")
        assert f'<meta name="syke-pair-token" content="{web_srv.web_pair_token}">' in served

        # Missing X-Syke-Pair-Token -> 403
        with pytest.raises(urllib.error.HTTPError) as e_missing:
            urllib.request.urlopen(
                urllib.request.Request(
                    f"{base}/api/pair/start",
                    data=b"{}",
                    method="POST",
                    headers={"Origin": base, "X-Syke-Local": "1"},
                ),
                timeout=3,
            )
        assert e_missing.value.code == 403

        # Wrong X-Syke-Pair-Token -> 403
        with pytest.raises(urllib.error.HTTPError) as e_wrong:
            urllib.request.urlopen(
                urllib.request.Request(
                    f"{base}/api/pair/start",
                    data=b"{}",
                    method="POST",
                    headers={
                        "Origin": base,
                        "X-Syke-Local": "1",
                        "X-Syke-Pair-Token": "wrong-token",
                    },
                ),
                timeout=3,
            )
        assert e_wrong.value.code == 403

        # Valid X-Syke-Pair-Token -> 200
        with urllib.request.urlopen(
            urllib.request.Request(
                f"{base}/api/pair/start",
                data=b"{}",
                method="POST",
                headers={
                    "Origin": base,
                    "X-Syke-Local": "1",
                    "X-Syke-Pair-Token": web_srv.web_pair_token,
                    "Content-Type": "application/json",
                },
            ),
            timeout=3,
        ) as r_ok:
            pair_data = json.loads(r_ok.read().decode("utf-8"))
        assert pair_data["ok"] is True
        urllib.request.urlopen(
            urllib.request.Request(
                f"{base}/api/pair/cancel",
                data=json.dumps({"session_id": pair_data["session_id"]}).encode("utf-8"),
                method="POST",
                headers={
                    "Origin": base,
                    "X-Syke-Local": "1",
                    "X-Syke-Pair-Token": web_srv.web_pair_token,
                    "Content-Type": "application/json",
                },
            ),
            timeout=3,
        ).close()
    finally:
        web_srv.stop()

    # 3. AskConfig.thinking_level validated with zero unknown-key warnings & shown in config CLI
    cfg_path = tmp_path / "ask_cfg.toml"
    cfg_path.write_text('[ask]\nthinking_level = "high"\ntimeout = 120\n', encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="syke.config_file"):
        loaded = config_file.load_config(cfg_path)
    assert loaded.ask.thinking_level == "high"
    assert not any("unknown key" in rec.message for rec in caplog.records)

    cfg_bad = tmp_path / "ask_cfg_bad.toml"
    cfg_bad.write_text('[ask]\nthinking_level = "bogus"\n', encoding="utf-8")
    fallback = config_file.load_config(cfg_bad)
    assert fallback.ask.thinking_level == "high"

    assert 'thinking_level = "high"' in config_file.generate_default_config("alice")

    runner = CliRunner()
    res_cfg = runner.invoke(cli, ["setup", "config", "show", "--json"])
    assert res_cfg.exit_code == 0, res_cfg.output
    cfg_json = json.loads(res_cfg.output)
    assert cfg_json["ask"]["thinking_level"] in config_file.THINKING_LEVELS
