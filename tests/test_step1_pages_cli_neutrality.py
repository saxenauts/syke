"""Step 1 tests: workspace/pages carve-out, sandbox IPC fallbacks, CWD guard & OSS neutrality."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

import syke.config as syke_config
import syke.daemon.ipc as daemon_ipc
from syke.cli_support.exit_codes import EXIT_HUMAN_REQUIRED
from syke.entrypoint import _ensure_accessible_cwd, cli
from syke.pages.bundle import bundle_html_file
from syke.pages.safe_reader import SafeReadError, SecretLeakError, safe_read_under_root


def _deny_network_dir(monkeypatch: pytest.MonkeyPatch, home: Path) -> Path:
    """Simulate a sandbox denying ~/.syke/network via PermissionError on os.listdir."""
    net_dir = home / ".syke" / "network"
    net_dir.mkdir(parents=True, exist_ok=True)
    real_listdir = os.listdir
    net_resolved = net_dir.resolve()

    def _guarded_listdir(path: Any = ".") -> list[str]:
        try:
            cand = Path(path).expanduser().resolve()
        except OSError:
            cand = Path(str(path))
        if cand == net_resolved or str(path).endswith("/.syke/network"):
            raise PermissionError(f"Sandbox denied read of {path}")
        return real_listdir(path)

    monkeypatch.setattr(os, "listdir", _guarded_listdir)
    return net_dir


# ---------------------------------------------------------------------------
# 1. safe_reader.py narrow workspace/pages carve-out & security boundaries
# ---------------------------------------------------------------------------


def test_safe_reader_allows_workspace_pages_and_relative_assets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "u"
    ws = home / ".syke" / "workspace"
    pages_dir = ws / "pages" / "quarterly-brief"
    (pages_dir / "styles").mkdir(parents=True)
    (pages_dir / "assets").mkdir(parents=True)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SYKE_WORKSPACE_ROOT", str(ws))
    monkeypatch.setattr(syke_config, "SYKE_HOME", home / ".syke")

    (pages_dir / "assets" / "dot.svg").write_text("<svg></svg>", encoding="utf-8")
    (pages_dir / "styles" / "main.css").write_text(
        "body { background: url(../assets/dot.svg); color: #222; }",
        encoding="utf-8",
    )
    (pages_dir / "app.js").write_text("console.log('ready');", encoding="utf-8")
    index = pages_dir / "index.html"
    index.write_text(
        "<!doctype html><html><head><title>Brief</title>"
        '<link rel="stylesheet" href="./styles/main.css"></head>'
        '<body><img src="./assets/dot.svg"><script src="./app.js"></script></body></html>',
        encoding="utf-8",
    )

    assert b"<title>Brief</title>" in safe_read_under_root(pages_dir, Path("index.html"))
    bundled = bundle_html_file(index, inline_external_fonts=False)
    assert bundled.title == "Brief"
    assert bundled.inlined_local_assets == 4  # css + css url() + img + script
    assert "data:image/svg+xml;base64," in bundled.html
    assert "console.log('ready');" in bundled.html


def test_safe_reader_still_denies_sensitive_syke_paths_nested_segments_and_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "u"
    syke_home = home / ".syke"
    ws = syke_home / "workspace"
    pages_dir = ws / "pages"
    demo = pages_dir / "demo"
    demo.mkdir(parents=True)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SYKE_WORKSPACE_ROOT", str(ws))
    monkeypatch.setattr(syke_config, "SYKE_HOME", syke_home)

    # 1. Sensitive ~/.syke subtrees outside workspace/pages remain 100% denied
    net_dir = syke_home / "network"
    net_dir.mkdir(parents=True)
    (net_dir / "device.nsec").write_text("nsec1secret", encoding="utf-8")
    (net_dir / "info.html").write_text("<h1>no</h1>", encoding="utf-8")
    with pytest.raises(SafeReadError):
        safe_read_under_root(net_dir, Path("device.nsec"))
    with pytest.raises(SafeReadError):
        safe_read_under_root(net_dir, Path("info.html"))

    (ws / "syke.db").write_bytes(b"sqlite")
    (ws / "MEMEX.md").write_text("# memex", encoding="utf-8")
    with pytest.raises(SafeReadError):
        safe_read_under_root(ws, Path("syke.db"))
    with pytest.raises(SafeReadError):
        safe_read_under_root(ws, Path("MEMEX.md"))

    control_dir = syke_home / "control"
    control_dir.mkdir(parents=True)
    (control_dir / "note.html").write_text("<h1>no</h1>", encoding="utf-8")
    with pytest.raises(SafeReadError):
        safe_read_under_root(control_dir, Path("note.html"))

    pi_dir = syke_home / "pi-agent"
    pi_dir.mkdir(parents=True)
    (pi_dir / "auth.json").write_text("{}", encoding="utf-8")
    with pytest.raises(SafeReadError):
        safe_read_under_root(pi_dir, Path("auth.json"))

    # Sibling prefix directory trick (`workspace/pages_evil`) stays denied
    evil_sibling = ws / "pages_evil"
    evil_sibling.mkdir(parents=True)
    (evil_sibling / "index.html").write_text("<h1>no</h1>", encoding="utf-8")
    with pytest.raises(SafeReadError):
        safe_read_under_root(evil_sibling, Path("index.html"))

    # 2. Denied segments & filenames nested INSIDE workspace/pages/ remain denied
    git_dir = pages_dir / ".git"
    git_dir.mkdir()
    (git_dir / "config").write_text("[core]", encoding="utf-8")
    with pytest.raises(SafeReadError):
        safe_read_under_root(pages_dir, Path(".git/config"))

    nested_syke = pages_dir / ".syke"
    nested_syke.mkdir()
    (nested_syke / "x.html").write_text("<h1>no</h1>", encoding="utf-8")
    with pytest.raises(SafeReadError):
        safe_read_under_root(pages_dir, Path(".syke/x.html"))

    (pages_dir / ".env").write_text("API_KEY=secret", encoding="utf-8")
    with pytest.raises(SafeReadError):
        safe_read_under_root(pages_dir, Path(".env"))

    (demo / "syke.db").write_bytes(b"sqlite")
    with pytest.raises(SafeReadError):
        safe_read_under_root(demo, Path("syke.db"))

    (demo / "cert.pem").write_text("CERT", encoding="utf-8")
    with pytest.raises(SafeReadError):
        safe_read_under_root(demo, Path("cert.pem"))

    # 3. Traversal out of workspace/pages/demo stays denied
    with pytest.raises(SafeReadError):
        safe_read_under_root(demo, Path("../../syke.db"))

    # 4. Symlinks inside workspace/pages/ pointing outside remain denied
    outside_secret = tmp_path / "outside.txt"
    outside_secret.write_text("secret-outside", encoding="utf-8")
    sym_file = demo / "escape.css"
    sym_file.symlink_to(outside_secret)
    with pytest.raises(SafeReadError):
        safe_read_under_root(demo, Path("escape.css"))

    sym_dir = demo / "linked_dir"
    sym_dir.symlink_to(net_dir)
    with pytest.raises(SafeReadError):
        safe_read_under_root(demo, Path("linked_dir/info.html"))

    # 5. Post-bundle secret scanning still fires inside workspace/pages/
    fake_aws = "AKIA" + "IOSFODNN7EXAMPLE"
    leaked_html = demo / "leaked.html"
    leaked_html.write_text(f"<html><body>{fake_aws}</body></html>", encoding="utf-8")
    with pytest.raises(SecretLeakError):
        bundle_html_file(leaked_html, inline_external_fonts=False)


def test_safe_reader_rejects_symlinked_workspace_pages_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "u"
    syke_home = home / ".syke"
    ws = syke_home / "workspace"
    net_dir = syke_home / "network"
    ws.mkdir(parents=True)
    net_dir.mkdir(parents=True)
    (net_dir / "leak.html").write_text("<h1>secret</h1>", encoding="utf-8")
    (ws / "pages").symlink_to(net_dir)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SYKE_WORKSPACE_ROOT", str(ws))
    monkeypatch.setattr(syke_config, "SYKE_HOME", syke_home)

    with pytest.raises(SafeReadError):
        safe_read_under_root(ws / "pages", Path("leak.html"))


def test_safe_reader_rejects_hardlinks_and_expanded_credential_denylist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "u"
    syke_home = home / ".syke"
    ws = syke_home / "workspace"
    pages_dir = ws / "pages"
    pages_dir.mkdir(parents=True)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SYKE_WORKSPACE_ROOT", str(ws))
    monkeypatch.setattr(syke_config, "SYKE_HOME", syke_home)

    # 1. Hardlinks inside allowed root must be rejected (prevents hardlinking secrets into pages/)
    secret_src = tmp_path / "private_notes.txt"
    secret_src.write_text("sensitive", encoding="utf-8")
    hardlink = pages_dir / "linked.html"
    os.link(secret_src, hardlink)
    with pytest.raises(SafeReadError, match="hardlink"):
        safe_read_under_root(pages_dir, Path("linked.html"))

    # 2. Expanded credential denylist synced with sandbox.py
    denied_rel_paths = [
        ".claude/settings.json",
        ".codex/config.toml",
        ".npmrc",
        ".pypirc",
        ".envrc",
        ".config/gh/hosts.yml",
        ".config/gh-enterprise/hosts.yml",
        ".syke/network/devices.json",
    ]
    for rel in denied_rel_paths:
        target = home / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("secret=1", encoding="utf-8")
        with pytest.raises(SafeReadError):
            safe_read_under_root(home, Path(rel))


def test_bundle_rejects_parent_dir_symlink_and_scans_base64_asset_raw_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "u"
    syke_home = home / ".syke"
    ws = syke_home / "workspace"
    pages_dir = ws / "pages"
    pages_dir.mkdir(parents=True)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SYKE_WORKSPACE_ROOT", str(ws))
    monkeypatch.setattr(syke_config, "SYKE_HOME", syke_home)

    # 1. Parent directory symlink escape (entrypoint itself is a regular file, parent is symlink)
    private_dir = home / "Documents" / "private"
    private_dir.mkdir(parents=True)
    (private_dir / "index.html").write_text("<html><body>Private</body></html>", encoding="utf-8")
    symlinked_parent = pages_dir / "sub"
    symlinked_parent.symlink_to(private_dir)
    with pytest.raises(SafeReadError, match="symlink"):
        bundle_html_file(symlinked_parent / "index.html", inline_external_fonts=False)

    # 2. Base64-encoded <img src> carrying a secret in raw bytes must be caught BEFORE base64!
    fake_aws = "AKIA" + "IOSFODNN7EXAMPLE"
    img_dir = tmp_path / "media_leak"
    img_dir.mkdir()
    (img_dir / "badge.svg").write_text(f"<svg><text>{fake_aws}</text></svg>", encoding="utf-8")
    img_html = img_dir / "index.html"
    img_html.write_text('<html><body><img src="./badge.svg"></body></html>', encoding="utf-8")
    with pytest.raises(SecretLeakError):
        bundle_html_file(img_html, inline_external_fonts=False)

    # 3. Base64-encoded CSS url(...) carrying a secret in raw bytes must be caught BEFORE base64!
    css_dir = tmp_path / "css_leak"
    css_dir.mkdir()
    fake_ant = "sk-ant-" + ("A" * 24)
    (css_dir / "bg.svg").write_text(f"<svg><!-- {fake_ant} --></svg>", encoding="utf-8")
    (css_dir / "style.css").write_text("body { background: url(./bg.svg); }", encoding="utf-8")
    css_html = css_dir / "index.html"
    css_html.write_text(
        '<html><head><link rel="stylesheet" href="./style.css"></head><body>Hi</body></html>',
        encoding="utf-8",
    )
    with pytest.raises(SecretLeakError):
        bundle_html_file(css_html, inline_external_fonts=False)

    # 4. Inline <style> url(...) carrying a secret must also be caught BEFORE base64!
    inline_dir = tmp_path / "inline_css_leak"
    inline_dir.mkdir()
    (inline_dir / "bg.svg").write_text(f"<svg><!-- {fake_ant} --></svg>", encoding="utf-8")
    inline_html = inline_dir / "index.html"
    inline_html.write_text(
        "<html><head><style>body{background:url(./bg.svg)}</style></head><body>Hi</body></html>",
        encoding="utf-8",
    )
    with pytest.raises(SecretLeakError):
        bundle_html_file(inline_html, inline_external_fonts=False)


# ---------------------------------------------------------------------------
# 2. Transparent sandbox IPC fallbacks across CLI commands
# ---------------------------------------------------------------------------


def test_sandbox_ipc_fallback_for_discovery_json_and_ro_socket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    _deny_network_dir(monkeypatch, tmp_path)

    called_users: list[str] = []

    def _fake_snapshot(user_id: str) -> dict[str, Any]:
        called_users.append(user_id)
        return {
            "ok": True,
            "this_machine": {"name": "peer-a", "os": "Linux", "is_admin": True},
            "peers": [
                {
                    "name": "peer-b",
                    "pubkey_prefix": "abcdef123456",
                    "os": "Darwin",
                    "can_ask": True,
                    "liveness": "awake",
                    "cached_notes_count": 2,
                }
            ],
            "pages": {"total": 3, "local_saved": 2, "peer_synced": 1},
            "network": {"sync_active": True, "outbox_pending": 0, "dead_letter_outbox": 0},
            "health": {"ok": True, "warnings": []},
        }

    monkeypatch.setattr(daemon_ipc, "daemon_status_snapshot", _fake_snapshot, raising=False)

    runner = CliRunner()
    res = runner.invoke(cli, ["--user", "alice", "--json"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["schema"] == "syke.orientation.v1"
    assert payload["ok"] is True
    assert called_users == ["alice"]
    assert payload["data"]["peers"][0]["name"] == "peer-b"
    assert payload["data"]["pages"]["total"] == 3
    assert payload["data"]["health"]["ok"] is True

    # Also verify full `syke.orientation.v1` envelope (exact shape daemon_status_snapshot returns)
    def _fake_full_envelope(user_id: str) -> dict[str, Any]:
        called_users.append(user_id)
        return {
            "schema": "syke.orientation.v1",
            "ok": True,
            "command": "syke --json",
            "timing_ms": 5,
            "data": {
                "this_machine": {"name": "peer-a", "os": "Linux"},
                "peers": [{"name": "peer-b", "liveness": "awake"}],
                "pages": {"total": 4, "local_saved": 3, "peer_synced": 1},
                "health": {"ok": True, "warnings": []},
            },
            "error": None,
            "next_actions": [],
        }

    monkeypatch.setattr(daemon_ipc, "daemon_status_snapshot", _fake_full_envelope, raising=False)
    res_env = runner.invoke(cli, ["--user", "alice", "--json"])
    assert res_env.exit_code == 0, res_env.output
    env_payload = json.loads(res_env.output)
    assert env_payload["schema"] == "syke.orientation.v1"
    assert env_payload["data"]["pages"]["total"] == 4

    # Also verify SYKE_DAEMON_RO_SOCKET triggers IPC snapshot even without PermissionError
    monkeypatch.setenv("SYKE_DAEMON_RO_SOCKET", str(tmp_path / "ro.sock"))
    res_ro = runner.invoke(cli, ["--user", "alice", "--json"])
    assert res_ro.exit_code == 0, res_ro.output
    assert len(called_users) == 3

    # When daemon IPC is unavailable, discovery still returns valid JSON (no PermissionError crash)
    def _unavail(user_id: str) -> dict[str, Any]:
        raise daemon_ipc.DaemonIpcUnavailable("socket missing")

    monkeypatch.setattr(daemon_ipc, "daemon_status_snapshot", _unavail, raising=False)
    res_degraded = runner.invoke(cli, ["--user", "alice", "--json"])
    assert res_degraded.exit_code == 0, res_degraded.output
    degraded = json.loads(res_degraded.output)
    assert degraded["schema"] == "syke.orientation.v1"
    assert any("sandbox" in w.lower() for w in degraded["data"]["health"]["warnings"])


def test_sandbox_ipc_fallbacks_for_peers_notes_inspect_and_memex_peer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    _deny_network_dir(monkeypatch, tmp_path)

    calls: list[tuple[str, Any]] = []

    def _fake_peer_notes(user_id: str, *, peer_needle: str | None = None) -> dict[str, Any]:
        calls.append(("notes", (user_id, peer_needle)))
        return {
            "ok": True,
            "notes": [
                {"peer_name": "peer-b", "topic": "deploy", "summary": "Cut release 1.2"},
                {"peer_name": "peer-b", "topic": "infra", "summary": "Updated relay config"},
            ],
        }

    def _fake_peer_inspect(user_id: str, *, peer_needle: str) -> dict[str, Any]:
        calls.append(("inspect", (user_id, peer_needle)))
        return {
            "ok": True,
            "peer": {
                "name": "peer-b",
                "pubkey": "b" * 64,
                "os": "Linux",
                "is_admin": True,
                "can_ask": True,
                "recent_notes": [],
            },
        }

    def _fake_memex_peer(user_id: str, *, peer_needle: str) -> dict[str, Any]:
        calls.append(("memex_peer", (user_id, peer_needle)))
        return {
            "ok": True,
            "peer": {
                "name": "peer-b",
                "pubkey": "b" * 64,
                "os": "Linux",
                "active_projects": ["syke"],
            },
            "notes": [{"id": "n1", "topic": "status", "summary": "All green", "created_at": 1}],
        }

    monkeypatch.setattr(daemon_ipc, "daemon_peer_notes", _fake_peer_notes, raising=False)
    monkeypatch.setattr(daemon_ipc, "daemon_peer_inspect", _fake_peer_inspect, raising=False)
    monkeypatch.setattr(daemon_ipc, "daemon_memex_peer", _fake_memex_peer, raising=False)

    runner = CliRunner()

    res_notes = runner.invoke(
        cli, ["--user", "alice", "peers", "notes", "--from", "peer-b", "--limit", "1", "--json"]
    )
    assert res_notes.exit_code == 0, res_notes.output
    notes_data = json.loads(res_notes.output)
    assert notes_data["ok"] is True
    assert notes_data["count"] == 1
    assert notes_data["notes"][0]["summary"] == "Cut release 1.2"

    res_inspect = runner.invoke(cli, ["--user", "alice", "peers", "inspect", "peer-b", "--json"])
    assert res_inspect.exit_code == 0, res_inspect.output
    inspect_data = json.loads(res_inspect.output)
    assert inspect_data["ok"] is True
    assert inspect_data["peer"]["name"] == "peer-b"

    res_memex = runner.invoke(cli, ["--user", "alice", "memex", "--peer", "peer-b", "--json"])
    assert res_memex.exit_code == 0, res_memex.output
    memex_data = json.loads(res_memex.output)
    assert memex_data["ok"] is True
    assert memex_data["peer"]["name"] == "peer-b"
    assert memex_data["notes"][0]["summary"] == "All green"

    assert calls == [
        ("notes", ("alice", "peer-b")),
        ("inspect", ("alice", "peer-b")),
        ("memex_peer", ("alice", "peer-b")),
    ]

    # Verify `_peer_error` from daemon IPC surfaces as structured self-healing JSON error
    def _fake_missing_inspect(user_id: str, *, peer_needle: str) -> dict[str, Any]:
        return {
            "_peer_error": {
                "code": "PEER_NOT_FOUND",
                "message": f"No paired peer matching {peer_needle!r}.",
                "exit_code": 2,
                "allowed_values": ["local", "peer-b"],
                "do_not_do": "Do NOT fall back to SSH.",
            }
        }

    monkeypatch.setattr(daemon_ipc, "daemon_peer_inspect", _fake_missing_inspect, raising=False)
    res_err = runner.invoke(cli, ["--user", "alice", "peers", "inspect", "ghost", "--json"])
    assert res_err.exit_code == 2
    err_json = json.loads(res_err.output)
    assert err_json["error"]["code"] == "PEER_NOT_FOUND"
    assert "peer-b" in err_json["error"]["allowed_values"]


def test_sandbox_ipc_fallbacks_for_page_save_list_remove_and_direct_key_wall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    _deny_network_dir(monkeypatch, tmp_path)

    html_file = tmp_path / "brief.html"
    html_file.write_text("<html><head><title>Brief</title></head><body>Hi</body></html>")

    save_calls: list[dict[str, Any]] = []
    list_calls: list[str] = []
    remove_calls: list[dict[str, Any]] = []

    def _fake_page_save(
        user_id: str,
        *,
        path: str,
        title: str | None = None,
        ttl_days: int | None = None,
    ) -> dict[str, Any]:
        save_calls.append({"user_id": user_id, "path": path, "title": title, "ttl_days": ttl_days})
        return {
            "ok": True,
            "id": "pg1234567890",
            "title": title or "Brief",
            "page_url": "https://view.mysyke.com/#page=pg1234567890",
            "source_path": path,
            # Ensure client strips any accidental secret fields
            "key_b64url": "MUST_BE_STRIPPED",
        }

    def _fake_page_list(user_id: str) -> dict[str, Any]:
        list_calls.append(user_id)
        return {
            "ok": True,
            "pages": [
                {
                    "id": "pg1234567890",
                    "title": "Brief",
                    "origin": "local",
                    "page_url": "https://view.mysyke.com/#page=pg1234567890",
                    "key_b64url": "MUST_BE_STRIPPED",
                }
            ],
        }

    def _fake_page_remove(
        user_id: str, *, page_id: str, delete_remote: bool = False
    ) -> dict[str, Any]:
        remove_calls.append(
            {"user_id": user_id, "page_id": page_id, "delete_remote": delete_remote}
        )
        return {
            "ok": True,
            "id": page_id,
            "title": "Brief",
            "remote_deleted": delete_remote,
        }

    monkeypatch.setattr(daemon_ipc, "daemon_page_save", _fake_page_save, raising=False)
    monkeypatch.setattr(daemon_ipc, "daemon_page_list", _fake_page_list, raising=False)
    monkeypatch.setattr(daemon_ipc, "daemon_page_remove", _fake_page_remove, raising=False)

    runner = CliRunner()

    # 1. HARD SAFETY WALL: --direct-key refuses inside sandbox even if _is_agent_env() is False!
    import syke.cli_commands.page as page_mod

    monkeypatch.setattr(page_mod, "_is_agent_env", lambda: False)
    blocked = runner.invoke(
        cli,
        ["--user", "alice", "page", "save", str(html_file), "--direct-key", "--json"],
    )
    assert blocked.exit_code == EXIT_HUMAN_REQUIRED, blocked.output
    assert json.loads(blocked.output)["error"]["code"] == "HUMAN_APPROVAL_REQUIRED"
    assert save_calls == []  # MUST NEVER proxy --direct-key through daemon_page_save!

    # 2. Normal `syke page save` proxies cleanly through daemon_page_save
    saved = runner.invoke(
        cli,
        [
            "--user",
            "alice",
            "page",
            "save",
            str(html_file),
            "--title",
            "Weekly Brief",
            "--ttl",
            "7d",
            "--json",
        ],
    )
    assert saved.exit_code == 0, saved.output
    saved_json = json.loads(saved.output)
    assert saved_json["ok"] is True
    assert saved_json["id"] == "pg1234567890"
    assert "MUST_BE_STRIPPED" not in saved.output
    assert save_calls == [
        {
            "user_id": "alice",
            "path": str(html_file.resolve()),
            "title": "Weekly Brief",
            "ttl_days": 7,
        }
    ]

    # 3. `syke page list` proxies cleanly through daemon_page_list
    listed = runner.invoke(cli, ["--user", "alice", "page", "list", "--json"])
    assert listed.exit_code == 0, listed.output
    listed_json = json.loads(listed.output)
    assert len(listed_json) == 1
    assert listed_json[0]["id"] == "pg1234567890"
    assert "MUST_BE_STRIPPED" not in listed.output
    assert list_calls == ["alice"]

    # 4. `syke page remove` proxies cleanly through daemon_page_remove
    removed = runner.invoke(cli, ["--user", "alice", "page", "remove", "pg1234567890", "--json"])
    assert removed.exit_code == 0, removed.output
    assert json.loads(removed.output)["remote_deleted"] is True

    removed_keep = runner.invoke(
        cli, ["--user", "alice", "page", "remove", "pg1234567890", "--keep-remote", "--json"]
    )
    assert removed_keep.exit_code == 0, removed_keep.output
    assert json.loads(removed_keep.output)["remote_deleted"] is False
    assert remove_calls == [
        {"user_id": "alice", "page_id": "pg1234567890", "delete_remote": True},
        {"user_id": "alice", "page_id": "pg1234567890", "delete_remote": False},
    ]

    # 5. Symlinked HTML entrypoint is rejected BEFORE IPC (never resolved to target path!)
    sym_html = tmp_path / "sym_brief.html"
    sym_html.symlink_to(html_file)
    save_calls.clear()
    sym_res = runner.invoke(cli, ["--user", "alice", "page", "save", str(sym_html), "--json"])
    assert sym_res.exit_code == 1
    assert "symlink" in json.loads(sym_res.output)["error"].lower()
    assert save_calls == []

    # 6. Server-side validation rejection (DaemonIpcRemoteError) is NOT misreported as unreachable
    class _FakeRemoteError(daemon_ipc.DaemonIpcUnavailable):
        pass

    monkeypatch.setattr(daemon_ipc, "DaemonIpcRemoteError", _FakeRemoteError, raising=False)

    def _reject_save(*_a: Any, **_kw: Any) -> dict[str, Any]:
        raise _FakeRemoteError("Refused: secret detected in page")

    monkeypatch.setattr(daemon_ipc, "daemon_page_save", _reject_save, raising=False)
    rej_res = runner.invoke(cli, ["--user", "alice", "page", "save", str(html_file), "--json"])
    assert rej_res.exit_code == 1
    rej_err = json.loads(rej_res.output)["error"]
    assert "Refused: secret detected" in rej_err
    assert "Could not reach local Syke daemon" not in rej_err


def test_sandbox_peers_list_daemon_unavailable_and_record_jsonl_topic_share(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    _deny_network_dir(monkeypatch, tmp_path)

    # 1. `syke peers --json` inside sandbox returns structured DAEMON_UNAVAILABLE (exit 4)
    def _fail_peer_list(_user_id: str) -> dict[str, Any]:
        raise daemon_ipc.DaemonIpcProtocolError("truncated frame")

    monkeypatch.setattr(daemon_ipc, "daemon_peer_list", _fail_peer_list, raising=False)
    import syke.cli_commands.pair as pair_mod

    monkeypatch.setattr(pair_mod, "daemon_peer_list", _fail_peer_list)
    runner = CliRunner()
    res_peers = runner.invoke(cli, ["--user", "alice", "peers", "--json"])
    assert res_peers.exit_code == 4, res_peers.output
    peers_err = json.loads(res_peers.output)
    assert peers_err["error"]["code"] == "DAEMON_UNAVAILABLE"

    # 2. `syke record --jsonl --topic deploy --share` forwards topic & share over IPC
    captured_records: list[dict[str, Any]] = []

    def _fake_admit(
        user_id: str, *, text: str, share: bool = False, topic: str = "record"
    ) -> dict[str, Any]:
        captured_records.append({"user_id": user_id, "text": text, "share": share, "topic": topic})
        return {"ok": True, "record_id": f"rec-{len(captured_records)}", "peers_notified": 1}

    monkeypatch.setattr(daemon_ipc, "daemon_record_admit", _fake_admit, raising=False)
    res_jsonl = runner.invoke(
        cli,
        ["--user", "alice", "record", "--jsonl", "--share", "--topic", "deploy", "--json"],
        input='{"event":"shipped"}\n{"event":"verified"}\n',
    )
    assert res_jsonl.exit_code == 0, res_jsonl.output
    jsonl_payload = json.loads(res_jsonl.output)
    assert jsonl_payload["accepted"] == 2
    assert jsonl_payload["shared"] is True
    assert jsonl_payload["peers_notified"] == 1
    assert captured_records == [
        {"user_id": "alice", "text": '{"event":"shipped"}', "share": True, "topic": "deploy"},
        {"user_id": "alice", "text": '{"event":"verified"}', "share": True, "topic": "deploy"},
    ]

    # 3. `syke ask --jobs` and `syke ask --job <id>` route through daemon IPC in sandbox
    monkeypatch.setattr(
        daemon_ipc,
        "daemon_peer_jobs",
        lambda uid, *, limit=20: {
            "ok": True,
            "jobs": [
                {"job_id": "ask_abc", "status": "queued", "target_name": "peer-b", "question": "hi"}
            ],
        },
        raising=False,
    )
    monkeypatch.setattr(
        daemon_ipc,
        "daemon_peer_job_get",
        lambda uid, *, job_id, wait_s=0.0: {
            "ok": True,
            "job": {
                "job_id": job_id,
                "status": "completed",
                "target_name": "peer-b",
                "question": "hi",
                "answer": "pong from peer-b",
            },
        },
        raising=False,
    )
    res_jobs = runner.invoke(cli, ["--user", "alice", "ask", "--jobs", "--json"])
    assert res_jobs.exit_code == 0, res_jobs.output
    assert json.loads(res_jobs.output)["jobs"][0]["job_id"] == "ask_abc"

    res_job = runner.invoke(cli, ["--user", "alice", "ask", "--job", "ask_abc", "--json"])
    assert res_job.exit_code == 0, res_job.output
    assert json.loads(res_job.output)["answer"] == "pong from peer-b"

    # 4. DaemonIpcProtocolError on peer ask returns exit 4 (DAEMON_UNAVAILABLE)
    monkeypatch.setattr(
        daemon_ipc,
        "daemon_peer_ask",
        lambda *_a, **_kw: (_ for _ in ()).throw(daemon_ipc.DaemonIpcProtocolError("bad json")),
        raising=False,
    )
    import syke.net.ask_remote as ask_remote_mod

    monkeypatch.setattr(
        ask_remote_mod,
        "daemon_peer_ask",
        lambda *_a, **_kw: (_ for _ in ()).throw(daemon_ipc.DaemonIpcProtocolError("bad json")),
    )
    res_ask_err = runner.invoke(cli, ["--user", "alice", "ask", "--on", "peer-b", "hi?", "--json"])
    assert res_ask_err.exit_code == 4, res_ask_err.output
    assert json.loads(res_ask_err.output)["error"]["code"] == "DAEMON_UNAVAILABLE"

    # 5. discovery.py catches DaemonIpcProtocolError cleanly without crashing --schema/--json
    monkeypatch.setattr(
        daemon_ipc,
        "daemon_status_snapshot",
        lambda _uid: (_ for _ in ()).throw(daemon_ipc.DaemonIpcProtocolError("bad header")),
        raising=False,
    )
    res_schema = runner.invoke(cli, ["--user", "alice", "--schema"])
    assert res_schema.exit_code == 0, res_schema.output
    assert json.loads(res_schema.output)["ok"] is True


def test_record_jsonl_share_non_ipc_queues_peer_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nostr_sdk import Keys

    from syke.net.devices import (
        ensure_owner_host_initialized,
        register_paired_peer,
        sign_device_cert,
    )
    from syke.net.keys import load_or_create_owner_identity
    from syke.net.outbox import NetOutboxDB

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SYKE_WORKSPACE_ROOT", str(tmp_path / ".syke" / "workspace"))
    monkeypatch.setenv("SYKE_CONTROL_ROOT", str(tmp_path / ".syke" / "control"))
    ensure_owner_host_initialized(home=tmp_path)
    owner = load_or_create_owner_identity(home=tmp_path)
    peer_pk = Keys.generate().public_key().to_hex()
    cert = sign_device_cert(
        owner, device_pubkey_hex=peer_pk, device_name="peer-b", device_os="Linux"
    )
    register_paired_peer(
        peer_pubkey=peer_pk, peer_name="peer-b", peer_os="Linux", cert_json=cert, home=tmp_path
    )

    runner = CliRunner()
    res = runner.invoke(
        cli,
        ["record", "--jsonl", "--share", "--topic", "ops", "--json"],
        input='{"note":"batch-1"}\n{"note":"batch-2"}\n',
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["ok"] is True
    assert payload["accepted"] == 2
    assert payload["shared"] is True
    assert payload["peers_notified"] >= 1
    assert len(NetOutboxDB(home=tmp_path).pending_outbox(include_backoff=True)) == 2


def test_canonical_skill_files_are_identical() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    assert (repo_root / "SKILL.md").read_text(encoding="utf-8") == (
        repo_root / "syke" / "distribution" / "SKILL.md"
    ).read_text(encoding="utf-8")


def test_hooks_syke_mesh_omits_ask_hint_when_no_askable_peers(tmp_path: Path) -> None:
    import subprocess
    import sys

    from syke.distribution.context_files import _get_skill_content
    from syke.distribution.hooks import install_harness_integrations
    from syke.net.devices import (
        ensure_owner_host_initialized,
        register_paired_peer,
        sign_device_cert,
    )
    from syke.net.keys import load_or_create_owner_identity

    fake_home = tmp_path / "phone_mesh"
    (fake_home / ".gemini" / "config").mkdir(parents=True)
    (fake_home / ".syke" / "workspace").mkdir(parents=True)
    (fake_home / ".syke" / "workspace" / "MEMEX.md").write_text(
        "# MEMEX\nClean.\n", encoding="utf-8"
    )
    install_harness_integrations(_get_skill_content(), home=fake_home)

    ensure_owner_host_initialized(home=fake_home)
    owner = load_or_create_owner_identity(home=fake_home)
    phone_pk = "d" * 64
    phone_cert = sign_device_cert(
        owner, device_pubkey_hex=phone_pk, device_name="Phone", device_os="iOS"
    )
    register_paired_peer(
        peer_pubkey=phone_pk,
        peer_name="Phone",
        peer_os="iOS",
        cert_json=phone_cert,
        home=fake_home,
    )

    agy_ss = fake_home / ".gemini" / "config" / "plugins" / "syke" / "scripts" / "session_start.py"
    proc = subprocess.run(
        [sys.executable, str(agy_ss)],
        input="{}",
        env={"HOME": str(fake_home), "PATH": ""},
        capture_output=True,
        text=True,
        check=True,
    )
    msg = json.loads(proc.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "<syke_mesh" in msg
    assert 'hint="syke --json"' in msg
    assert "syke ask --on <peer>" not in msg.split("<syke_mesh", 1)[1].split("/>", 1)[0]


def test_sandbox_ipc_fallback_for_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    _deny_network_dir(monkeypatch, tmp_path)

    admit_calls: list[dict[str, Any]] = []

    def _fake_record_admit(user_id: str, *, text: str, share: bool = False) -> dict[str, Any]:
        admit_calls.append({"user_id": user_id, "text": text, "share": share})
        return {
            "ok": True,
            "record_id": f"rec-{len(admit_calls)}",
            "peers_notified": 2 if share else 0,
        }

    monkeypatch.setattr(daemon_ipc, "daemon_record_admit", _fake_record_admit, raising=False)

    runner = CliRunner()
    res_local = runner.invoke(cli, ["--user", "alice", "record", "Shipped step 1", "--json"])
    assert res_local.exit_code == 0, res_local.output
    local_data = json.loads(res_local.output)
    assert local_data == {"ok": True, "record_id": "rec-1", "shared": False, "peers_notified": 0}

    res_share = runner.invoke(
        cli, ["--user", "alice", "record", "Notify peers", "--share", "--json"]
    )
    assert res_share.exit_code == 0, res_share.output
    share_data = json.loads(res_share.output)
    assert share_data == {"ok": True, "record_id": "rec-2", "shared": True, "peers_notified": 2}

    assert admit_calls == [
        {"user_id": "alice", "text": "Shipped step 1", "share": False},
        {"user_id": "alice", "text": "Notify peers", "share": True},
    ]


# ---------------------------------------------------------------------------
# 3. Startup os.getcwd() guard (macOS TCC / deleted CWD resilience)
# ---------------------------------------------------------------------------


def test_entrypoint_getcwd_permission_error_falls_back_to_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    chdir_targets: list[Path] = []

    def _broken_getcwd() -> str:
        raise PermissionError("Operation not permitted")

    def _fake_chdir(path: Any) -> None:
        chdir_targets.append(Path(path))

    monkeypatch.setattr(os, "getcwd", _broken_getcwd)
    monkeypatch.setattr(os, "chdir", _fake_chdir)

    _ensure_accessible_cwd()
    assert chdir_targets == [tmp_path]


# ---------------------------------------------------------------------------
# 4. Anti-leak & OSS neutrality regression checks
# ---------------------------------------------------------------------------


def test_no_personal_machine_names_or_apple_only_leaks() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    strict_files = [
        repo_root / "syke" / "cli_support" / "discovery.py",
        repo_root / "syke" / "net" / "ask_remote.py",
        repo_root / "syke" / "entrypoint.py",
        repo_root / "syke" / "cli_commands" / "pair.py",
        repo_root / "syke" / "cli_commands" / "record.py",
        repo_root / "syke" / "cli_commands" / "page.py",
        repo_root / "syke" / "cli_commands" / "status.py",
        repo_root / "syke" / "cli_commands" / "ask.py",
        repo_root / "syke" / "cli_commands" / "share.py",
        repo_root / "syke" / "distribution" / "hooks.py",
        repo_root / "SKILL.md",
        repo_root / "syke" / "distribution" / "SKILL.md",
        repo_root / "README.md",
    ]

    forbidden_structural_leaks = (
        r"(?:/Users/[A-Za-z0-9._-]+/|/home/[A-Za-z0-9._-]+/|C:\\Users\\[A-Za-z0-9._-]+\\)",
        r"[A-Za-z0-9._%+-]+@gmail\.com\b",
        r"\.vps\.[a-z0-9.-]+",
        (
            r"\b(?!127\.0\.0\.1\b|0\.0\.0\.0\b|10\.\d+\.\d+\.\d+\b|"
            r"192\.168\.\d+\.\d+\b|172\.(?:1[6-9]|2\d|3[01])\.\d+\.\d+\b|"
            r"169\.254\.\d+\.\d+\b)"
            r"(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}"
            r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\b"
        ),
        r"\bssh\s+[A-Za-z0-9._-]+@[A-Za-z0-9._-]+",
        r"""--on\s+(?!<peer>\b|auto\b|peer\b|\[|\{|["'$%])[A-Za-z0-9._-]+""",
    )
    forbidden_apple_only = (
        r"\bfor your macs?\b",
        r"\bfor their macs?\b",
        r"\bmacs?\s*&\s*ipad\b",
        r"\bmac or ipad\b",
        r"\bsibling macs?\b",
        r"\bco-admin macs?\b",
        r"\bpaired macs?\b",
        r"\bpeer macs?\b",
        r"\bsecond mac\b",
        r"\biphone or ipad\b",
        r"\biphone\s*&\s*ipad\b",
        r"\biphone/ipad\b",
        r"\bsleeping macs?\b",
        r"\bzero access to your mac\b",
        r"\bscan qr on your mac\b",
    )

    for path in strict_files:
        raw_text = path.read_text(encoding="utf-8")
        text = raw_text.lower()
        for pattern in forbidden_structural_leaks:
            assert not re.search(pattern, raw_text, flags=re.IGNORECASE), (
                f"OSS-neutrality leak {pattern!r} found in {path.name}"
            )
        for pattern in forbidden_apple_only:
            assert not re.search(pattern, text), (
                f"Apple-only phrasing {pattern!r} found in {path.name}"
            )
