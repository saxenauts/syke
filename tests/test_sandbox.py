"""Tests for the OS sandbox profile generation, live Seatbelt enforcement, Node pi_tools jail,
child env bounding, bash spill hygiene, and symlink/FIFO defenses."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from syke.daemon import ipc as ipc_mod
from syke.db import SykeDB
from syke.llm import pi_client
from syke.memory.learned import operating_notes_tokens, render_operating_notes_block
from syke.pages.safe_reader import SafeReadError, safe_read_under_root
from syke.runtime import child_env, pi_settings
from syke.runtime import sandbox as sandbox_mod
from syke.runtime.child_env import (
    build_child_process_env,
    darwin_user_temp_dir,
    temp_paths_from_env,
)
from syke.runtime.prompt_context import build_prompt
from syke.runtime.sandbox import (
    _parent_listing_paths,
    _path_aliases,
    generate_seatbelt_profile,
    sandbox_available,
    sandbox_enabled,
    sandbox_read_paths,
    write_sandbox_profile,
)
from syke.runtime.self_view import _operating_notes_line

_NODE_PI_STUB = """\
export function createBashTool(cwd, opts) { return { name: "bash", cwd, ...opts }; }
export function createReadTool(cwd, opts) { return { name: "read", cwd, operations: opts.operations }; }
export function createEditTool(cwd, opts) { return { name: "edit", cwd, operations: opts.operations }; }
export function createWriteTool(cwd, opts) { return { name: "write", cwd, operations: opts.operations }; }
"""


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


def _populate_claude_fixtures(home: Path) -> tuple[dict[str, Path], dict[str, Path]]:
    """Create readable Claude evidence files and denied Claude credential files under *home*."""
    mac_desktop = home / "Library" / "Application Support" / "Claude"
    linux_desktop = home / ".config" / "Claude"
    win_desktop = home / "AppData" / "Roaming" / "Claude"

    readable: dict[str, Path] = {
        "cc_project": home / ".claude" / "projects" / "test" / "s.jsonl",
        "cc_memory": home / ".claude" / "projects" / "test" / "memory" / "MEMORY.md",
        "cc_transcript": home / ".claude" / "transcripts" / "t.jsonl",
        "cc_history": home / ".claude" / "history.jsonl",
        "cc_claude_md": home / ".claude" / "CLAUDE.md",
        "cc_settings": home / ".claude" / "settings.json",
        "cc_settings_local": home / ".claude" / "settings.local.json",
        "cd_mac_agent": mac_desktop / "local-agent-mode-sessions" / "org" / "session.jsonl",
        "cd_mac_code": mac_desktop / "claude-code-sessions" / "org" / "meta.json",
        "cd_mac_idb_ldb": (
            mac_desktop / "IndexedDB" / "https_claude.ai_0.indexeddb.leveldb" / "000001.ldb"
        ),
        "cd_mac_idb_log": (
            mac_desktop / "IndexedDB" / "https_claude.ai_0.indexeddb.leveldb" / "000002.log"
        ),
        "cd_linux_agent": linux_desktop / "local-agent-mode-sessions" / "a" / "s.json",
        "cd_win_idb": (
            win_desktop / "IndexedDB" / "https_claude.ai_0.indexeddb.leveldb" / "000003.ldb"
        ),
    }
    for key, path in readable.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"readable:{key}\n", encoding="utf-8")

    denied: dict[str, Path] = {
        "cc_dot_creds": home / ".claude" / ".credentials.json",
        "cc_dot_creds_sealed": home / ".claude" / ".credentials.json.sealed",
        "cc_creds": home / ".claude" / "credentials.json",
        "cc_auth": home / ".claude" / "auth.json",
        "cc_settings_custom": home / ".claude" / "settings-custom.json",
        "cc_root_json": home / ".claude.json",
        "cd_mac_cookies": mac_desktop / "Cookies",
        "cd_mac_cookies_journal": mac_desktop / "Cookies-journal",
        "cd_mac_config": mac_desktop / "config.json",
        "cd_mac_buddy": mac_desktop / "buddy-tokens.json",
        "cd_mac_cli_key": mac_desktop / "cli-session-handles.key",
        "cd_mac_local_storage": mac_desktop / "Local Storage" / "leveldb" / "000001.ldb",
        "cd_mac_session_storage": mac_desktop / "Session Storage" / "x",
        "cd_mac_net_state": mac_desktop / "Network Persistent State",
        "cd_mac_partitions": mac_desktop / "Partitions" / "p1" / "Cookies",
        "cd_linux_config": linux_desktop / "config.json",
        "cd_linux_cookies": linux_desktop / "Cookies",
        "cd_win_config": win_desktop / "config.json",
        "cd_win_local_storage": win_desktop / "Local Storage" / "leveldb" / "000001.ldb",
    }
    for key, path in denied.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"secret:{key}\n", encoding="utf-8")

    return readable, denied


def _workspace(tmp_path: Path) -> Path:
    return tmp_path / "workspace"


def _sandboxed(cmd: list[str], profile_path: Path) -> list[str]:
    return ["/usr/bin/sandbox-exec", "-f", str(profile_path), *cmd]


def test_profile_declares_the_current_authority_boundary(monkeypatch, tmp_path: Path) -> None:
    from syke.runtime import sandbox as sandbox_module

    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    control = tmp_path / "control"
    runtime = control / "runtime"
    home.mkdir(exist_ok=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))

    profile = generate_seatbelt_profile(
        workspace,
        control_root=control,
        runtime_root=runtime,
    )

    assert "(deny default)" in profile
    assert "(deny file-read*)" in profile
    assert "(allow network-outbound)" in profile
    assert "(allow system-socket)" in profile
    assert '(allow file-read* (subpath "/usr"))' in profile
    assert f'(allow file-read* (subpath "{workspace.resolve()}"))' in profile
    assert f'(allow file-write* (subpath "{workspace.resolve()}"))' in profile
    assert f'(allow file-read* (subpath "{home.resolve()}"))' in profile
    assert f'(allow file-write* (subpath "{home.resolve()}"))' not in profile

    core = Path(sandbox_module.__file__).resolve().parents[1]
    assert f'(allow file-read* (subpath "{core}"))' in profile
    assert f'(allow file-write* (subpath "{core}"))' not in profile
    assert f'(allow file-read* (subpath "{control.resolve()}"))' in profile
    assert f'(allow file-write* (subpath "{runtime.resolve()}"))' in profile
    for name in ("sessions", "receipts", "records", "recovery"):
        assert f'(deny file-write* (subpath "{control.resolve() / name}"))' in profile
    assert "signals" not in profile
    assert "Legacy runtime pointer" not in profile


def test_sandbox_read_paths_default_to_home(monkeypatch, tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))

    assert sandbox_read_paths() == (str(home.resolve()),)


@pytest.mark.platform
def test_profile_enforces_home_read_only_and_syke_write_boundary(
    monkeypatch, tmp_path: Path
) -> None:
    if not sandbox_available():
        pytest.fail("macOS sandbox-exec is unavailable")
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    source_file = home / "notes.txt"
    source_file.write_text("remember this\n", encoding="utf-8")
    dot_dir = home / ".private"
    dot_dir.mkdir()
    dot_file = dot_dir / "note.txt"
    dot_file.write_text("also readable\n", encoding="utf-8")
    ssh_config = home / ".ssh" / "config"
    ssh_config.parent.mkdir()
    ssh_config.write_text("ordinary config\n", encoding="utf-8")
    codex_config = home / ".codex" / "config.toml"
    codex_config.parent.mkdir()
    codex_config.write_text("model = 'configured'\n", encoding="utf-8")
    pi_auth = home / ".syke" / "pi-agent" / "auth.json"
    pi_auth.parent.mkdir(parents=True)
    pi_auth.write_text("placeholder credential\n", encoding="utf-8")
    workspace = tmp_path / "workspace"
    control = tmp_path / "control"
    workspace.mkdir()
    protected_file = control / "receipts" / "cycle.json"
    protected_file.parent.mkdir(parents=True)
    protected_file.write_text('{"status":"completed"}\n', encoding="utf-8")
    runtime = control / "runtime"
    runtime.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("SYKE_CONTROL_ROOT", str(control))

    profile_path = write_sandbox_profile(workspace)
    assert profile_path is not None
    try:
        read_result = subprocess.run(
            _sandboxed(
                [
                    "/bin/cat",
                    str(source_file),
                    str(dot_file),
                    str(codex_config),
                ],
                profile_path,
            ),
            check=False,
            capture_output=True,
            text=True,
        )
        credential_results = [
            subprocess.run(
                _sandboxed(["/bin/cat", str(secret)], profile_path),
                check=False,
                capture_output=True,
                text=True,
            )
            for secret in (pi_auth, ssh_config)
        ]
        workspace_result = subprocess.run(
            _sandboxed(["/usr/bin/touch", str(workspace / "allowed")], profile_path),
            check=False,
            capture_output=True,
            text=True,
        )
        runtime_result = subprocess.run(
            _sandboxed(["/usr/bin/touch", str(runtime / "allowed")], profile_path),
            check=False,
            capture_output=True,
            text=True,
        )
        control_result = subprocess.run(
            _sandboxed(["/usr/bin/touch", str(control / "blocked")], profile_path),
            check=False,
            capture_output=True,
            text=True,
        )
        protected_write_result = subprocess.run(
            _sandboxed(
                ["/bin/sh", "-c", 'printf changed >> "$1"', "sh", str(protected_file)],
                profile_path,
            ),
            check=False,
            capture_output=True,
            text=True,
        )
        create_result = subprocess.run(
            _sandboxed(["/usr/bin/touch", str(home / "blocked")], profile_path),
            check=False,
            capture_output=True,
            text=True,
        )
        edit_result = subprocess.run(
            _sandboxed(
                ["/bin/sh", "-c", 'printf changed >> "$1"', "sh", str(source_file)],
                profile_path,
            ),
            check=False,
            capture_output=True,
            text=True,
        )
        rename_result = subprocess.run(
            _sandboxed(["/bin/mv", str(dot_file), str(dot_dir / "renamed.txt")], profile_path),
            check=False,
            capture_output=True,
            text=True,
        )
        delete_result = subprocess.run(
            _sandboxed(["/bin/rm", str(source_file)], profile_path),
            check=False,
            capture_output=True,
            text=True,
        )
    finally:
        profile_path.unlink(missing_ok=True)

    assert read_result.returncode == 0
    assert read_result.stdout == "remember this\nalso readable\nmodel = 'configured'\n"
    for credential_result in credential_results:
        assert credential_result.returncode != 0
        assert "placeholder credential" not in credential_result.stdout
        assert "ordinary config" not in credential_result.stdout
    assert workspace_result.returncode == 0
    assert (workspace / "allowed").exists()
    assert runtime_result.returncode == 0
    assert (runtime / "allowed").exists()
    assert control_result.returncode != 0
    assert not (control / "blocked").exists()
    assert protected_write_result.returncode != 0
    assert protected_file.read_text(encoding="utf-8") == '{"status":"completed"}\n'
    assert create_result.returncode != 0
    assert edit_result.returncode != 0
    assert rename_result.returncode != 0
    assert delete_result.returncode != 0
    assert not (home / "blocked").exists()
    assert source_file.read_text(encoding="utf-8") == "remember this\n"
    assert dot_file.read_text(encoding="utf-8") == "also readable\n"
    assert not (dot_dir / "renamed.txt").exists()


@pytest.mark.platform
def test_model_tools_write_syke_db_but_cannot_delete_its_wal(tmp_path: Path) -> None:
    if not sandbox_available():
        pytest.fail("macOS sandbox-exec is unavailable")
    import sqlite3

    workspace = tmp_path / "workspace"
    control = tmp_path / "control"
    workspace.mkdir()
    (control / "runtime").mkdir(parents=True)
    db_path = workspace / "syke.db"
    profile_path = tmp_path / "profile.sb"
    profile_path.write_text(
        generate_seatbelt_profile(workspace, control_root=control), encoding="utf-8"
    )
    host = sqlite3.connect(db_path)
    host.execute("PRAGMA journal_mode=WAL")
    host.execute("CREATE TABLE t (x)")
    host.commit()

    write = subprocess.run(
        _sandboxed(["/usr/bin/sqlite3", str(db_path), "INSERT INTO t VALUES (1)"], profile_path),
        check=False,
        capture_output=True,
        text=True,
    )
    removals = [
        subprocess.run(_sandboxed(cmd, profile_path), check=False, capture_output=True)
        for cmd in (
            ["/bin/rm", "-f", f"{db_path}-wal", f"{db_path}-shm"],
            ["/bin/mv", f"{db_path}-wal", str(workspace / "moved")],
            ["/bin/rm", str(db_path)],
        )
    ]

    assert write.returncode == 0, write.stderr
    assert all(result.returncode != 0 for result in removals)
    assert Path(f"{db_path}-wal").exists()
    assert host.execute("SELECT count(*) FROM t").fetchone() == (1,)
    host.close()


def test_parent_listing_uses_literal_ancestors_and_macos_aliases(tmp_path: Path) -> None:
    paths = _parent_listing_paths(["/Users/test/.claude/projects", "/private/tmp/syke/bin"])
    assert {"/", "/Users", "/Users/test", "/Users/test/.claude"} <= set(paths)
    assert {"/tmp", "/tmp/syke"} <= set(paths)
    assert "/tmp/syke/bin" in _path_aliases("/private/tmp/syke/bin")

    profile = generate_seatbelt_profile(_workspace(tmp_path))
    parent_rules = [
        line for line in profile.splitlines() if line.startswith("(allow") and "literal" in line
    ]
    assert parent_rules
    assert all("file-read*" in line and "subpath" not in line for line in parent_rules)


def test_redirected_caller_tmpdir_cannot_strand_child_runtime_temp(
    monkeypatch, tmp_path: Path
) -> None:
    """#46 regression: a caller with a redirected $TMPDIR must never yield a
    profile whose temp allow-list excludes the temp dir the child will use.

    Mirrors the PiRuntime.start wiring: the child env comes from
    build_child_process_env and the profile gets that env's temp paths as
    extra_temp_dirs.
    """
    redirected = tmp_path / "harness-tmp"
    redirected.mkdir()
    monkeypatch.setenv("TMPDIR", str(redirected))
    monkeypatch.delenv("TMP", raising=False)
    monkeypatch.delenv("TEMP", raising=False)
    monkeypatch.delenv("SYKE_PI_TMPDIR", raising=False)

    env = build_child_process_env({}, provider=None)
    profile = generate_seatbelt_profile(
        _workspace(tmp_path),
        extra_temp_dirs=temp_paths_from_env(env),
    )

    child_tmp = env["TMPDIR"]
    assert f'(allow file-read* (subpath "{child_tmp}"))' in profile
    assert f'(allow file-write* (subpath "{child_tmp}"))' not in profile

    if sys.platform == "darwin":
        darwin_temp = darwin_user_temp_dir()
        if darwin_temp:
            # The child is steered to the macOS per-user temp, not the
            # caller's redirected dir, and the profile allows it.
            assert child_tmp == darwin_temp


@pytest.mark.platform
def test_unique_temp_file_per_call(tmp_path: Path) -> None:
    if not sandbox_available():
        pytest.fail("macOS sandbox-exec is unavailable")
    p1 = write_sandbox_profile(_workspace(tmp_path))
    p2 = write_sandbox_profile(_workspace(tmp_path))
    assert p1 is not None and p2 is not None
    assert p1 != p2  # Different files — no race
    p1.unlink(missing_ok=True)
    p2.unlink(missing_ok=True)


def test_sandbox_activation_requires_macos_availability_and_no_override(monkeypatch) -> None:
    with patch.object(sys, "platform", "linux"):
        assert sandbox_available() is False

    monkeypatch.setattr("syke.runtime.sandbox.sandbox_available", lambda: True)
    monkeypatch.delenv("SYKE_DISABLE_SANDBOX", raising=False)
    assert sandbox_enabled() is True

    monkeypatch.setenv("SYKE_DISABLE_SANDBOX", "1")
    assert sandbox_enabled() is False


def test_seatbelt_profile_ro_socket_credentials_gh_rule_and_remote_readonly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    ws = tmp_path / "workspace"
    ctrl = tmp_path / "control"
    rt = ctrl / "runtime"
    ws.mkdir()
    rt.mkdir(parents=True)

    allowed_files = {
        "ghostty": home / ".config" / "ghostty" / "config",
        "ghc": home / ".config" / "ghc" / "ghci.conf",
        "pi_session": home / ".pi" / "agent" / "sessions" / "s.jsonl",
        "opencode_storage": home / ".local" / "share" / "opencode" / "storage" / "sess.json",
        "opencode_db": home / ".local" / "share" / "opencode" / "opencode.db",
        "claude_settings": home / ".claude" / "settings.json",
    }
    denied_files = {
        "gh": home / ".config" / "gh" / "hosts.yml",
        "gh_work": home / ".config" / "gh-work" / "hosts.yml",
        "pi_auth": home / ".pi" / "agent" / "auth.json",
        "opencode_auth": home / ".local" / "share" / "opencode" / "auth.json",
        "claude_settings_glm": home / ".claude" / "settings-glm.json",
    }
    for key, path in {**allowed_files, **denied_files}.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"payload:{key}\n", encoding="utf-8")
    (home / ".config" / "syke").mkdir(parents=True, exist_ok=True)

    appdata = tmp_path / "custom_appdata"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(ipc_mod, "IPC_DIR", home / ".config" / "syke")

    denied = {Path(p).resolve() for p in sandbox_mod._credential_deny_paths()}
    assert (home / ".claude").resolve() not in denied
    assert (home / ".config" / "ghostty").resolve() not in denied
    assert (home / ".config" / "ghc").resolve() not in denied
    for expected in (
        home / ".config" / "gh",
        home / ".config" / "gh-work",
        home / ".pi" / "agent" / "auth.json",
        home / ".local" / "share" / "opencode" / "auth.json",
        home / ".codex" / "auth.json",
        home / ".claude" / ".credentials.json",
        home / ".claude" / "settings-glm.json",
        home / ".claude.json",
        home / ".kube",
        home / ".docker",
        home / ".npmrc",
        home / ".pypirc",
        appdata / "Claude" / "config.json",
    ):
        assert expected.resolve() in denied

    # safe_reader mirrors tightened gh* & external Pi/OpenCode auth.json rules
    for key in ("ghostty", "ghc", "pi_session", "opencode_storage", "opencode_db"):
        assert safe_read_under_root(home, allowed_files[key]).decode().strip() == f"payload:{key}"
    for key in ("gh", "gh_work", "pi_auth", "opencode_auth"):
        with pytest.raises(SafeReadError):
            safe_read_under_root(home, denied_files[key])

    priv_sock = (home / ".config" / "syke" / "daemon-alice.sock").resolve()
    ro_sock = (home / ".config" / "syke" / "daemon-alice-ro.sock").resolve()

    sb_rw = generate_seatbelt_profile(
        ws, control_root=ctrl, runtime_root=rt, remote_readonly=False, daemon_socket_path=ro_sock
    )
    assert "(allow signal (target same-sandbox))" in sb_rw
    assert f'(deny network-outbound (remote unix-socket (path-literal "{priv_sock}")))' in sb_rw
    assert f'(allow network-outbound (remote unix-socket (path-literal "{ro_sock}")))' in sb_rw
    assert (
        f'(allow network-outbound (remote unix-socket (path-literal "{priv_sock}")))' not in sb_rw
    )
    assert '(deny file-read* (regex #"/\\.env($|\\.|/|rc$)"))' in sb_rw
    assert '(deny file-write* (regex #"/\\.env($|\\.|/|rc$)"))' in sb_rw
    assert '(deny network-outbound (remote ip "localhost:' in sb_rw
    assert r"/\.claude/settings-[^/]+\.json$" in sb_rw
    assert "ghostty" not in sb_rw
    assert "/.syke/network" in sb_rw

    # remote_readonly denies network*, workspace writes, and NEVER allows privileged socket
    sb_ro = generate_seatbelt_profile(
        ws, control_root=ctrl, runtime_root=rt, remote_readonly=True, daemon_socket_path=priv_sock
    )
    assert "(deny network*)" in sb_ro
    assert "(allow network-outbound)" not in sb_ro
    assert f'(allow file-write* (subpath "{ws.resolve()}"))' not in sb_ro
    assert (
        f'(allow network-outbound (remote unix-socket (path-literal "{priv_sock}")))' not in sb_ro
    )
    assert f'(deny network-outbound (remote unix-socket (path-literal "{priv_sock}")))' in sb_ro

    # Strict SYKE_DISABLE_SANDBOX parsing ("0"/"false" never disable sandboxing)
    monkeypatch.setattr(sandbox_mod, "sandbox_backend", lambda: "restricted_js")
    for non_disable in ("", "0", "false", "False", "no", "off"):
        monkeypatch.setenv("SYKE_DISABLE_SANDBOX", non_disable)
        assert sandbox_mod.is_sandbox_disabled() is False
        assert sandbox_enabled() is True
    for do_disable in ("1", "true", "TRUE", "yes", " YES "):
        monkeypatch.setenv("SYKE_DISABLE_SANDBOX", do_disable)
        assert sandbox_mod.is_sandbox_disabled() is True
        assert sandbox_enabled() is False


@pytest.mark.platform
def test_seatbelt_live_ro_uds_credentials_dotenv_rename_and_localhost_web_port(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    if sys.platform != "darwin" or not sandbox_available():
        pytest.fail("macOS sandbox-exec is unavailable")

    home = tmp_path / "home"
    ws = tmp_path / "workspace"
    ctrl = tmp_path / "control"
    rt = ctrl / "runtime"
    ws.mkdir()
    rt.mkdir(parents=True)

    secret_files = {
        "dotenv": ws / ".env",
        "dotenv_local": ws / ".env.local",
        "dotenvrc": ws / ".envrc",
        "codex_auth": home / ".codex" / "auth.json",
        "claude_creds": home / ".claude" / ".credentials.json",
        "claude_settings_custom": home / ".claude" / "settings-custom.json",
        "claude_root": home / ".claude.json",
        "kube": home / ".kube" / "config",
        "docker": home / ".docker" / "config.json",
        "npmrc": home / ".npmrc",
        "pypirc": home / ".pypirc",
        "gh": home / ".config" / "gh" / "hosts.yml",
        "gh_work": home / ".config" / "gh-work" / "hosts.yml",
        "pi_auth": home / ".pi" / "agent" / "auth.json",
        "opencode_auth": home / ".local" / "share" / "opencode" / "auth.json",
    }
    ok_files = {
        "child_env_py": ws / "child_env.py",
        "codex_cfg": home / ".codex" / "config.toml",
        "claude_proj": home / ".claude" / "projects" / "demo" / "session.jsonl",
        "ghostty": home / ".config" / "ghostty" / "config",
        "ghc": home / ".config" / "ghc" / "ghci.conf",
        "pi_sess": home / ".pi" / "agent" / "sessions" / "s.jsonl",
        "opencode_store": home / ".local" / "share" / "opencode" / "storage" / "sess.json",
    }
    for key, path in {**secret_files, **ok_files}.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"payload:{key}\n", encoding="utf-8")

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(ipc_mod, "IPC_DIR", home / ".config" / "syke")

    # Bind real AF_UNIX sockets in a short /tmp dir (<104-byte sun_path limit) + localhost web port
    web_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    web_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    web_sock.bind(("127.0.0.1", 0))
    web_port = web_sock.getsockname()[1]
    web_sock.listen(2)
    monkeypatch.setenv("SYKE_WEB_PORT", str(web_port))

    with tempfile.TemporaryDirectory(prefix="sykesb-", dir="/tmp") as short_td:
        sdir = Path(short_td).resolve()
        priv_sock = sdir / "daemon-alice.sock"
        ro_sock = sdir / "daemon-alice-ro.sock"
        s_priv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s_ro = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s_priv.bind(str(priv_sock))
        s_priv.listen(1)
        s_ro.bind(str(ro_sock))
        s_ro.listen(1)
        try:
            prof_path = sdir / "live.sb"
            prof_path.write_text(
                generate_seatbelt_profile(
                    ws,
                    control_root=ctrl,
                    runtime_root=rt,
                    remote_readonly=False,
                    daemon_socket_path=ro_sock,
                ),
                encoding="utf-8",
            )

            for key, secret_file in secret_files.items():
                r = subprocess.run(
                    _sandboxed(["/bin/cat", str(secret_file)], prof_path),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                assert r.returncode != 0, f"Seatbelt unexpectedly allowed reading {key}"
                assert r.stdout == ""

            for key, ok_file in ok_files.items():
                r = subprocess.run(
                    _sandboxed(["/bin/cat", str(ok_file)], prof_path),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                assert r.returncode == 0, f"Seatbelt unexpectedly blocked {key}: {r.stderr}"
                assert r.stdout == f"payload:{key}\n"

            # Renaming .env inside writable workspace MUST be blocked
            mv_env = subprocess.run(
                _sandboxed(
                    ["/bin/mv", str(ws / ".env"), str(ws / "renamed_secret.txt")], prof_path
                ),
                capture_output=True,
                text=True,
                check=False,
            )
            assert mv_env.returncode != 0
            assert (ws / ".env").exists() and not (ws / "renamed_secret.txt").exists()

            # Connecting to local web server port MUST be blocked by Seatbelt (not exec error)
            py_bin = "/usr/bin/python3"
            web_probe = subprocess.run(
                _sandboxed(
                    [
                        py_bin,
                        "-c",
                        f"import socket; socket.create_connection(('127.0.0.1', {web_port}), timeout=1); print('OPEN')",
                    ],
                    prof_path,
                ),
                capture_output=True,
                text=True,
                check=False,
            )
            assert web_probe.returncode != 0
            assert "OPEN" not in web_probe.stdout
            assert "execvp()" not in web_probe.stderr

            # UDS: privileged socket denied, RO socket allowed
            uds_code = (
                "import socket, sys; s = socket.socket(socket.AF_UNIX); "
                "s.connect(sys.argv[1]); print('OK')"
            )
            res_priv = subprocess.run(
                _sandboxed([py_bin, "-c", uds_code, str(priv_sock)], prof_path),
                capture_output=True,
                text=True,
                check=False,
            )
            assert res_priv.returncode != 0
            assert "OK" not in res_priv.stdout
            assert "execvp()" not in res_priv.stderr

            res_ro = subprocess.run(
                _sandboxed([py_bin, "-c", uds_code, str(ro_sock)], prof_path),
                capture_output=True,
                text=True,
                check=False,
            )
            assert res_ro.returncode == 0, res_ro.stderr
            assert res_ro.stdout.strip() == "OK"
        finally:
            s_priv.close()
            s_ro.close()
            web_sock.close()


@pytest.mark.platform
def test_seatbelt_live_claude_code_and_desktop_allow_deny_split(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    if sys.platform != "darwin" or not sandbox_available():
        pytest.fail("macOS sandbox-exec is unavailable")

    home = tmp_path / "home"
    ws = tmp_path / "workspace"
    ctrl = tmp_path / "control"
    rt = ctrl / "runtime"
    ws.mkdir()
    rt.mkdir(parents=True)
    readable, denied = _populate_claude_fixtures(home)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))

    profile_path = write_sandbox_profile(ws, control_root=ctrl, runtime_root=rt)
    assert profile_path is not None

    # Create settings-*.json AFTER profile generation to prove dynamic regex deny
    late_settings = home / ".claude" / "settings-created-later.json"
    late_settings.write_text("secret:late\n", encoding="utf-8")
    denied["cc_settings_late"] = late_settings

    try:
        for label, ok_path in readable.items():
            res = subprocess.run(
                _sandboxed(["/bin/cat", str(ok_path)], profile_path),
                capture_output=True,
                text=True,
                check=False,
            )
            assert res.returncode == 0, f"Seatbelt blocked {label}: {res.stderr}"
            assert res.stdout == f"readable:{label}\n"

        for label, secret_path in denied.items():
            res = subprocess.run(
                _sandboxed(["/bin/cat", str(secret_path)], profile_path),
                capture_output=True,
                text=True,
                check=False,
            )
            assert res.returncode != 0, f"Seatbelt allowed reading {label} ({secret_path})"
            assert res.stdout == ""
    finally:
        profile_path.unlink(missing_ok=True)


def test_pi_tools_node_syntax_restricted_js_bwrap_gh_and_cross_os_bypasses(
    tmp_path: Path,
) -> None:
    node = _find_node()
    pi_tools_src = Path(__file__).resolve().parents[1] / "syke" / "runtime" / "pi_tools.mjs"
    check = subprocess.run([node, "--check", str(pi_tools_src)], capture_output=True, text=True)
    assert check.returncode == 0, check.stderr

    stage = _stage_pi_tools(tmp_path)
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ctrl = tmp_path / "control"
    rt_dir = ctrl / "runtime"
    xdg_dir = tmp_path / "xdg"
    real_ssh = tmp_path / "real_ssh"
    ws.mkdir(parents=True)
    (ctrl / "records").mkdir(parents=True)
    (xdg_dir / "syke").mkdir(parents=True)
    real_ssh.mkdir(parents=True)
    (real_ssh / "id_rsa").write_text("PRIVATE KEY\n", encoding="utf-8")

    (home / ".syke" / "network").mkdir(parents=True)
    (home / ".syke" / "network" / "device.nsec").write_text("secret\n", encoding="utf-8")
    (home / ".ssh").symlink_to(real_ssh)
    for rel, txt in {
        ".syke/.env": "A=1\n",
        ".syke/.env.prod": "B=2\n",
        ".syke/.envrc": "C=3\n",
        ".codex/auth.json": "secret\n",
        ".codex/config.toml": "ok=1\n",
        ".kube/config": "secret\n",
        ".docker/config.json": "secret\n",
        ".npmrc": "secret\n",
        ".pypirc": "secret\n",
        ".config/gh/hosts.yml": "secret\n",
        ".config/gh-work/hosts.yml": "secret\n",
        ".config/ghostty/config": "theme=dark\n",
        ".config/ghc/ghci.conf": ":set +t\n",
        ".pi/agent/auth.json": "secret\n",
        ".pi/agent/sessions/s.jsonl": "ok\n",
        ".local/share/opencode/auth.json": "secret\n",
        ".local/share/opencode/storage/sess.json": "ok\n",
        ".config/syke/daemon-alice.sock": "sock\n",
    }.items():
        p = home / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(txt, encoding="utf-8")

    (ws / "child_env.py").write_text("ALLOWED=1\n", encoding="utf-8")
    (ws / ".env").write_text("W1=1\n", encoding="utf-8")
    (ws / ".env.local").write_text("W2=2\n", encoding="utf-8")
    (ws / ".envrc").write_text("W3=3\n", encoding="utf-8")
    (ws / "syke.db").write_text("sqlite\n", encoding="utf-8")
    (ws / "env_symlink.txt").symlink_to(ws / ".env")
    (ws / "escape_link.txt").symlink_to(home / "outside.txt")
    ro_sock = home / ".config" / "syke" / "daemon-alice-ro.sock"

    script = stage / "check_sandbox.mjs"
    script.write_text(
        r"""
import fs from "node:fs";
import path from "node:path";
import registerSykeTools, { assertPathAllowed, buildBwrapArgs } from "./pi_tools.mjs";

const cfg = JSON.parse(process.env.CFG);

// 1. Fail-closed restricted_js & unknown backend without workspace -> ONLY read
const readOnlyChecks = {};
for (const backend of ["restricted_js", "bogus_unknown_backend"]) {
  process.env.HOME = cfg.home;
  process.env.SYKE_SANDBOX_BACKEND = backend;
  delete process.env.SYKE_SANDBOX_WORKSPACE;
  delete process.env.SYKE_SANDBOX_RUNTIME;
  delete process.env.SYKE_TOOL_READONLY;
  const tools = [];
  registerSykeTools({ registerTool: (t) => tools.push(t) });
  const readTool = tools.find((t) => t.name === "read");
  const res = {};
  for (const [k, p] of Object.entries(cfg.readFiles)) {
    try {
      await readTool.operations.readFile(p);
      res[k] = true;
    } catch {
      res[k] = false;
    }
  }
  readOnlyChecks[backend] = { toolNames: tools.map((t) => t.name), res };
}

// 2. bwrap args (namespaces, missing runtime /tmp, XDG mask, symlinked ~/.ssh, .env masks, dynamic roSock)
const bwrapEnv = {
  HOME: cfg.home,
  XDG_RUNTIME_DIR: cfg.xdg,
  SYKE_SANDBOX_WORKSPACE: cfg.ws,
  SYKE_SANDBOX_RUNTIME: cfg.missingRuntime,
  SYKE_DAEMON_RO_SOCKET: cfg.roSock,
};
const argsBeforeSock = buildBwrapArgs({ readOnly: false, env: bwrapEnv });
fs.writeFileSync(cfg.roSock, "");
const argsAfterSock = buildBwrapArgs({ readOnly: false, env: bwrapEnv });

// 3. Darwin case-insensitive & Win32 NTFS path bypasses
const checkBlocked = (cases, env, platform) => {
  const out = {};
  for (const [k, p] of Object.entries(cases)) {
    try {
      assertPathAllowed(p, env, { platform });
      out[k] = false;
    } catch {
      out[k] = true;
    }
  }
  return out;
};
const darwinBlocked = checkBlocked({
  upperSsh: path.join(cfg.home, ".SSH", "id_rsa"),
  upperSyke: path.join(cfg.home, ".SYKE", "network", "device.nsec"),
  upperEnv: path.join(cfg.ws, ".ENV"),
  envrc: path.join(cfg.ws, ".ENVRC"),
  upperSock: path.join(cfg.home, ".config", "SYKE", "DAEMON-ALICE.SOCK"),
}, { HOME: cfg.home }, "darwin");

const winBlocked = checkBlocked({
  extPrefix: "\\\\?\\C:\\Users\\alice\\.ssh\\id_rsa",
  devPrefix: "\\\\.\\C:\\Users\\alice\\.env",
  adsEnv: "C:\\Users\\alice\\.env::$DATA",
  adsStream: "C:\\Users\\alice\\ws\\note.txt:secret",
  trailingDot: "C:\\Users\\alice\\.env.",
  trailingSpaceDir: "C:\\Users\\alice\\.ssh \\id_rsa",
  upperSsh: "C:\\Users\\alice\\.SSH\\id_rsa",
  ghCliAppData: "C:\\Users\\alice\\AppData\\Roaming\\GitHub CLI\\hosts.yml",
}, { USERPROFILE: "C:\\Users\\alice", APPDATA: "C:\\Users\\alice\\AppData\\Roaming" }, "win32");

// 4. restricted_js jailed rw (read/edit/write, NO bash) vs readOnly=true
fs.mkdirSync(cfg.runtimeDir, { recursive: true });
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
  readOnlyChecks,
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

    read_files = {
        "child_env_py": str(ws / "child_env.py"),
        "codex_config": str(home / ".codex" / "config.toml"),
        "ghostty": str(home / ".config" / "ghostty" / "config"),
        "ghc": str(home / ".config" / "ghc" / "ghci.conf"),
        "pi_session": str(home / ".pi" / "agent" / "sessions" / "s.jsonl"),
        "opencode_storage": str(home / ".local" / "share" / "opencode" / "storage" / "sess.json"),
        "dotenv": str(ws / ".env"),
        "dotenv_local": str(ws / ".env.local"),
        "dotenv_symlink": str(ws / "env_symlink.txt"),
        "codex_auth": str(home / ".codex" / "auth.json"),
        "kube": str(home / ".kube" / "config"),
        "docker": str(home / ".docker" / "config.json"),
        "npmrc": str(home / ".npmrc"),
        "pypirc": str(home / ".pypirc"),
        "gh": str(home / ".config" / "gh" / "hosts.yml"),
        "gh_work": str(home / ".config" / "gh-work" / "hosts.yml"),
        "pi_auth": str(home / ".pi" / "agent" / "auth.json"),
        "opencode_auth": str(home / ".local" / "share" / "opencode" / "auth.json"),
        "priv_sock": str(home / ".config" / "syke" / "daemon-alice.sock"),
    }
    proc = subprocess.run(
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
                    "missingRuntime": str(tmp_path / "missing_runtime"),
                    "xdg": str(xdg_dir),
                    "roSock": str(ro_sock),
                    "readFiles": read_files,
                }
            ),
        },
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)

    for backend in ("restricted_js", "bogus_unknown_backend"):
        blk = data["readOnlyChecks"][backend]
        assert blk["toolNames"] == ["read"]
        for ok_key in (
            "child_env_py",
            "codex_config",
            "ghostty",
            "ghc",
            "pi_session",
            "opencode_storage",
        ):
            assert blk["res"][ok_key] is True, f"{backend} blocked readable {ok_key}"
        for deny_key in (
            "dotenv",
            "dotenv_local",
            "dotenv_symlink",
            "codex_auth",
            "kube",
            "docker",
            "npmrc",
            "pypirc",
            "gh",
            "gh_work",
            "pi_auth",
            "opencode_auth",
            "priv_sock",
        ):
            assert blk["res"][deny_key] is False, f"{backend} allowed denied {deny_key}"

    args_before = data["argsBeforeSock"]
    args_after = data["argsAfterSock"]
    assert args_before.index("--unshare-pid") < args_before.index("--proc")
    assert args_before.index("--unshare-ipc") < args_before.index("--proc")
    assert "--tmpfs" in args_before and "/tmp" in args_before
    assert str(xdg_dir / "syke") in args_before
    tmpfs_targets = [args_before[i + 1] for i, v in enumerate(args_before) if v == "--tmpfs"]
    assert str(home / ".ssh") in tmpfs_targets
    assert str(real_ssh.resolve()) in tmpfs_targets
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
    assert str(ro_sock) not in args_before and str(ro_sock) in args_after

    assert all(data["darwinBlocked"].values()), data["darwinBlocked"]
    assert all(data["winBlocked"].values()), data["winBlocked"]
    assert data["rwToolNames"] == ["read", "edit", "write"]
    assert data["roToolNames"] == ["read"]
    assert data["okWriteContent"] == "hello"
    assert all(data["writeBlocked"].values()), data["writeBlocked"]


def test_pi_tools_node_claude_allow_deny_bwrap_win32_and_hop_guard(tmp_path: Path) -> None:
    node = _find_node()
    stage = _stage_pi_tools(tmp_path)
    fake_home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()
    readable, denied = _populate_claude_fixtures(fake_home)

    late_settings = fake_home / ".claude" / "settings-dynamic-new.json"
    symlink_to_late = ws / "sneaky_settings.json"
    symlink_to_late.symlink_to(late_settings)

    harness = stage / "run_claude_checks.mjs"
    harness.write_text(
        r"""
import { writeFileSync } from "node:fs";
import registerSykeTools, {
  assertPathAllowed,
  buildBwrapArgs,
  createSykeToolsExtension,
} from "./pi_tools.mjs";

const cfg = JSON.parse(process.env.TEST_CFG);
const tools = [];
registerSykeTools({ registerTool: (t) => tools.push(t) });
const readTool = tools.find((t) => t.name === "read");

writeFileSync(cfg.lateSettings, "secret:late\n", "utf8");

const readResults = {};
for (const [label, filePath] of Object.entries(cfg.readable)) {
  try {
    const buf = await readTool.operations.readFile(filePath);
    readResults[label] = { ok: true, text: buf.toString("utf8") };
  } catch (err) {
    readResults[label] = { ok: false, error: String(err.message || err) };
  }
}

const denyResults = {};
for (const [label, filePath] of Object.entries(cfg.denied)) {
  try {
    await readTool.operations.readFile(filePath);
    denyResults[label] = { ok: true };
  } catch (err) {
    denyResults[label] = { ok: false, error: String(err.message || err) };
  }
}

const winChecks = {};
const winEnv = {
  USERPROFILE: "C:\\Users\\demo",
  APPDATA: "C:\\Users\\demo\\AppData\\Roaming",
};
for (const [label, p] of [
  ["win_cc_project", "C:\\Users\\demo\\.claude\\projects\\demo\\s.jsonl"],
  ["win_cc_creds", "C:\\Users\\demo\\.claude\\.credentials.json"],
  ["win_cc_settings_custom", "C:\\Users\\demo\\.claude\\settings-custom.json"],
  ["win_cd_idb", "C:\\Users\\demo\\AppData\\Roaming\\Claude\\IndexedDB\\https_claude.ai_0.indexeddb.leveldb\\000001.ldb"],
  ["win_cd_cookies", "C:\\Users\\demo\\AppData\\Roaming\\Claude\\Cookies"],
  ["win_cd_config", "C:\\Users\\demo\\AppData\\Roaming\\Claude\\config.json"],
  ["win_cd_local_storage", "C:\\Users\\demo\\AppData\\Roaming\\Claude\\Local Storage\\leveldb\\000001.ldb"],
]) {
  try {
    assertPathAllowed(p, winEnv, { platform: "win32" });
    winChecks[label] = true;
  } catch {
    winChecks[label] = false;
  }
}

const bwrapArgs = buildBwrapArgs({ readOnly: true, env: process.env });

const hopTools = [];
createSykeToolsExtension({
  getTurnContext: () => ({ askHop: 2, threadId: "th_hop" }),
})({ registerTool: (t) => hopTools.push(t) });
const spawnWorker = hopTools.find((t) => t.name === "spawn_worker");
const hopPeerResult = await spawnWorker.execute("tc_hop_peer", {
  task: "Ask another peer",
  on_peer: "peer-b",
});

let localAtHop2Err = null;
try {
  await spawnWorker.execute("tc_hop_local", { task: "Local investigation" });
} catch (err) {
  localAtHop2Err = String(err.message || err);
}

process.stdout.write(JSON.stringify({
  readResults,
  denyResults,
  winChecks,
  bwrapArgs,
  hopPeerResult,
  localAtHop2Err,
}));
""",
        encoding="utf-8",
    )

    cfg = {
        "readable": {k: str(v) for k, v in readable.items()},
        "denied": {
            **{k: str(v) for k, v in denied.items()},
            "cc_settings_late": str(late_settings),
            "cc_settings_symlink": str(symlink_to_late),
        },
        "lateSettings": str(late_settings),
    }
    proc = subprocess.run(
        [node, str(harness)],
        cwd=ws,
        env={
            "HOME": str(fake_home),
            "PATH": os.environ.get("PATH", ""),
            "SYKE_SANDBOX_BACKEND": "restricted_js",
            "TEST_CFG": json.dumps(cfg),
        },
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)

    for label in readable:
        assert data["readResults"][label] == {"ok": True, "text": f"readable:{label}\n"}
    for label in cfg["denied"]:
        assert data["denyResults"][label]["ok"] is False

    assert data["winChecks"]["win_cc_project"] is True
    assert data["winChecks"]["win_cd_idb"] is True
    for win_blocked in (
        "win_cc_creds",
        "win_cc_settings_custom",
        "win_cd_cookies",
        "win_cd_config",
        "win_cd_local_storage",
    ):
        assert data["winChecks"][win_blocked] is False

    bwrap_args = data["bwrapArgs"]
    claude_dir_resolved = str((fake_home / ".claude").resolve())
    assert not any(
        bwrap_args[i] == "--tmpfs" and bwrap_args[i + 1] == claude_dir_resolved
        for i in range(len(bwrap_args) - 1)
    )
    for masked in (
        fake_home / ".claude" / ".credentials.json",
        fake_home / ".claude" / "settings-custom.json",
        fake_home / ".claude.json",
        fake_home / "Library" / "Application Support" / "Claude" / "Cookies",
        fake_home / "Library" / "Application Support" / "Claude" / "Local Storage",
    ):
        assert str(masked.resolve()) in bwrap_args

    hop_res = data["hopPeerResult"]
    assert hop_res.get("isError") is True
    assert "hop limit" in hop_res["content"][0]["text"].lower()
    assert data["localAtHop2Err"] is not None
    assert "socket is unavailable" in data["localAtHop2Err"].lower()


def test_trace_snapshot_never_copies_symlink_or_fifo_and_operating_notes_nofollow(
    tmp_path: Path, db: SykeDB, user_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Trace snapshot skips symlinked SKILL.md, symlinked skill folder, and FIFO
    workspace = tmp_path / "workspace"
    secret = tmp_path / "hidden" / "SKILL.md"
    secret.parent.mkdir()
    secret.write_text("placeholder credential\n", encoding="utf-8")
    skills = workspace / "skills"
    for name in ("kept", "linked", "pipe"):
        (skills / name).mkdir(parents=True)
    (skills / "kept" / "SKILL.md").write_text(
        "---\nname: kept\ndescription: Reuse the memory writer.\n---\n", encoding="utf-8"
    )
    (skills / "linked" / "SKILL.md").symlink_to(secret)
    (skills / "folder").symlink_to(secret.parent, target_is_directory=True)
    os.mkfifo(skills / "pipe" / "SKILL.md")

    control = tmp_path / "control"
    identity = pi_settings.record_launch_identity(
        control, pi_settings.launch_skill_paths(workspace)
    )
    snapshot = (control / "prompts" / f"{identity}.json").read_text(encoding="utf-8")
    assert "Reuse the memory writer." in snapshot
    assert "placeholder credential" not in snapshot

    # 2. Symlinked OPERATING.md (existing & dangling) never enters prompts or token counts
    sentinel = "Private fixture must not enter a model prompt."
    for idx, target_exists in enumerate((True, False)):
        ws = tmp_path / f"ws_sym_{idx}"
        ws.mkdir()
        target = tmp_path / f"private_fixture_{idx}"
        if target_exists:
            target.write_text(sentinel, encoding="utf-8")
        (ws / "OPERATING.md").symlink_to(target)
        prompt = build_prompt(ws, db=db, user_id=user_id, now="2026-08-14 21:00 PDT (UTC-7)")
        assert sentinel not in prompt
        assert "could not be read" in prompt
        assert operating_notes_tokens(ws) is None
        assert "could not be read" in _operating_notes_line(ws)

    # 3. TOCTOU symlink substitution during os.open rejected with and without O_NOFOLLOW
    original_open = os.open
    for idx, nofollow_available in enumerate((True, False)):
        ws = tmp_path / f"ws_toctou_{idx}"
        ws.mkdir()
        notes = ws / "OPERATING.md"
        notes.write_text("Ordinary operating notes.", encoding="utf-8")
        target = tmp_path / f"toctou_secret_{idx}"
        target.write_text(sentinel, encoding="utf-8")
        with monkeypatch.context() as mp:
            if not nofollow_available:
                mp.setattr(os, "O_NOFOLLOW", 0, raising=False)

            def _replace_before_open(path: Path, flags: int, _n=notes, _t=target) -> int:
                _n.unlink()
                _n.symlink_to(_t)
                return original_open(path, flags)

            mp.setattr(os, "open", _replace_before_open)
            block = render_operating_notes_block(ws)
            assert sentinel not in block
            assert "could not be read" in block


def test_pi_bash_spill_cleanup_only_removes_owned_files_under_runtime_tmp(tmp_path: Path) -> None:
    runtime_tmp = tmp_path / "control" / "runtime" / "tmp"
    runtime_tmp.mkdir(parents=True)
    owned = runtime_tmp / "pi-bash-0123456789abcdef.log"
    unreported = runtime_tmp / "pi-bash-fedcba9876543210.log"
    outside = tmp_path / "pi-bash-1111222233334444.log"
    owned.write_text("full output", encoding="utf-8")
    unreported.write_text("unreported", encoding="utf-8")
    outside.write_text("outside", encoding="utf-8")

    assert (
        pi_client.pi_bash_spill_path_from_event(
            {
                "type": "tool_execution_update",
                "toolName": "bash",
                "partialResult": {"details": {"fullOutputPath": str(owned)}},
            },
            runtime_tmp,
        )
        == owned
    )
    assert (
        pi_client.pi_bash_spill_path_from_event(
            {
                "type": "tool_execution_end",
                "toolName": "bash",
                "result": {"details": {"fullOutputPath": str(owned)}},
            },
            runtime_tmp,
        )
        == owned
    )
    assert (
        pi_client.pi_bash_spill_path_from_event(
            {
                "type": "tool_execution_end",
                "toolName": "bash",
                "result": {
                    "content": [{"type": "text", "text": f"Full output: {owned}"}],
                    "details": {},
                },
            },
            runtime_tmp,
        )
        is None
    )
    assert (
        pi_client.pi_bash_spill_path_from_event(
            {
                "type": "tool_execution_end",
                "toolName": "bash",
                "result": {"details": {"fullOutputPath": str(outside)}},
            },
            runtime_tmp,
        )
        is None
    )
    assert (
        pi_client.pi_bash_spill_path_from_event(
            {
                "type": "tool_execution_end",
                "toolName": "read",
                "result": {"details": {"fullOutputPath": str(owned)}},
            },
            runtime_tmp,
        )
        is None
    )

    pi_client.remove_pi_bash_spills({owned})
    assert not owned.exists()
    assert unreported.read_text(encoding="utf-8") == "unreported"
    assert outside.read_text(encoding="utf-8") == "outside"


def test_child_env_strips_host_secrets_stays_bounded_and_uses_darwin_tmpdir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runtime_tmp = tmp_path / "runtime-tmp"
    runtime_tmp.mkdir()
    monkeypatch.setattr(child_env.sys, "platform", "linux")
    monkeypatch.delenv("SYKE_PI_TMPDIR", raising=False)
    for key, value in {
        "HOME": "/tmp/home",
        "PATH": "/usr/bin:/bin",
        "LANG": "en_US.UTF-8",
        "TMPDIR": str(runtime_tmp),
        "OPENAI_API_KEY": "host-openai",
        "ANTHROPIC_API_KEY": "opted-in-anthropic",
        "UNSAFE_SECRET": "must-not-leak",
        "CLAUDECODE": "1",
        "PI_CODING_AGENT_DIR": "/tmp/pi-agent",
        "SYKE_PI_PASSTHROUGH_ENV": "ANTHROPIC_API_KEY",
    }.items():
        monkeypatch.setenv(key, value)

    env = build_child_process_env(
        {"OPENAI_API_KEY": "runtime-openai", "AZURE_OPENAI_API_KEY": "runtime-azure"},
        provider="openai",
    )
    assert env["OPENAI_API_KEY"] == "runtime-openai"
    assert env["ANTHROPIC_API_KEY"] == "opted-in-anthropic"
    assert env["AZURE_OPENAI_API_KEY"] == "runtime-azure"
    assert env["PI_CODING_AGENT_DIR"] == "/tmp/pi-agent"
    assert env["TMPDIR"] == env["TMP"] == env["TEMP"] == str(runtime_tmp)
    assert "UNSAFE_SECRET" not in env
    assert "CLAUDECODE" not in env

    # Darwin per-user temp directory steering
    darwin_tmp = tmp_path / "darwin"
    darwin_tmp.mkdir()
    monkeypatch.setattr(child_env.sys, "platform", "darwin")
    monkeypatch.setattr(
        child_env.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, f"{darwin_tmp}\n", ""),
    )
    darwin_env = build_child_process_env({"TMPDIR": str(runtime_tmp)}, provider="openai-codex")
    assert darwin_env["TMPDIR"] == darwin_env["TMP"] == darwin_env["TEMP"] == str(darwin_tmp)
