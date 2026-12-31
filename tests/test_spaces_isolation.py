"""Comprehensive isolation tests for Minimal Leak-Proof Spaces wiring."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from nostr_sdk import Keys

from syke.cli_commands import record as record_cmd
from syke.control import admit_record, pending_records
from syke.daemon import ipc as ipc_mod
from syke.daemon.daemon import SykeDaemon
from syke.daemon.ipc import (
    AMBIENT_SANDBOX_SCOPES,
    DaemonIpcRemoteError,
    DaemonIpcServer,
    ScopedIpcRegistry,
    daemon_record_admit,
)
from syke.distribution.context_files import _get_skill_content
from syke.distribution.hooks import install_harness_integrations
from syke.entrypoint import PRIMARY_COMMANDS, cli
from syke.llm.backends import pi_synthesis
from syke.net.devices import (
    ensure_owner_host_initialized,
    load_or_create_owner_identity,
    register_paired_peer,
    sign_device_cert,
)
from syke.net.outbox import NetOutboxDB
from syke.net.runtime import (
    SykeNetRuntime,
    compute_local_evidence_watermark,
    emit_post_synthesis_peer_note,
)
from syke.net.sync import backfill_cards_to_peers
from syke.pages.bundle import bundle_html_file
from syke.pages.store import (
    load_pins,
    migrate_local_only_pins,
    update_pin_if_unchanged,
    upsert_pin,
)
from syke.spaces import add_space, load_spaces, remove_space


def _setup_paired_mesh(home: Path) -> Keys:
    """Initialize an owner identity and one paired peer under ``home``."""
    ensure_owner_host_initialized(home=home)
    owner = load_or_create_owner_identity(home=home)
    peer_keys = Keys.generate()
    peer_pk = peer_keys.public_key().to_hex()
    cert = sign_device_cert(
        owner,
        device_pubkey_hex=peer_pk,
        device_name="sibling-node",
        device_os="Linux",
    )
    register_paired_peer(
        peer_pubkey=peer_pk,
        peer_name="sibling-node",
        peer_os="Linux",
        cert_json=cert,
        home=home,
    )
    return peer_keys


# ── 1. Pages store monotonic local_only wall & migration ─────────────────────


def test_store_monotonic_local_only_and_migration(tmp_path: Path) -> None:
    home = tmp_path / "home"
    work_dir = tmp_path / "vault-work"
    pub_dir = tmp_path / "public-notes"
    work_dir.mkdir(parents=True)
    pub_dir.mkdir(parents=True)

    work_html = work_dir / "roadmap.html"
    pub_html = pub_dir / "blog.html"
    work_html.write_text("<html><body>Secret roadmap</body></html>", encoding="utf-8")
    pub_html.write_text("<html><body>Public blog</body></html>", encoding="utf-8")

    # Initially saved as cloud-synced pins before any Space exists
    upsert_pin(
        {
            "id": "workpin12345",
            "page_rev": 1,
            "title": "Secret Roadmap",
            "source_path": str(work_html.resolve()),
            "sha256": "a" * 64,
            "relay_url": "https://relay.example.com",
            "viewer_url": "https://view.mysyke.com",
            "key_b64url": "supersecretkey",
        },
        home=home,
    )
    upsert_pin(
        {
            "id": "pubpin678901",
            "page_rev": 1,
            "title": "Public Blog",
            "source_path": str(pub_html.resolve()),
            "sha256": "b" * 64,
            "relay_url": "https://relay.example.com",
            "viewer_url": "https://view.mysyke.com",
            "key_b64url": "pubkey123",
        },
        home=home,
    )

    # Register a local_only Space covering work_dir and migrate pins
    add_space("vault", [str(work_dir)], name="Vault", local_only=True, home=home)
    migrated = migrate_local_only_pins(home=home)
    assert migrated == 1
    # Idempotent on second run
    assert migrate_local_only_pins(home=home) == 0

    pins = {p["id"]: p for p in load_pins(home=home)}
    wpin = pins["workpin12345"]
    ppin = pins["pubpin678901"]
    assert wpin["local_only"] is True
    assert wpin["space_id"] == "vault"
    assert wpin["viewer_url"] == "#page=workpin12345"
    assert "relay_url" not in wpin
    assert "key_b64url" not in wpin

    assert ppin["local_only"] is False
    assert ppin["viewer_url"] == "https://view.mysyke.com"
    assert ppin["relay_url"] == "https://relay.example.com"

    # Remove the Space from config — monotonic invariant MUST still hold on re-upsert!
    assert remove_space("vault", home=home) is True

    # Attempt downgrade by same source_path
    downgraded_by_src = upsert_pin(
        {
            "id": "workpin12345",
            "page_rev": 2,
            "title": "Attempt Downgrade",
            "source_path": str(work_html.resolve()),
            "relay_url": "https://relay.example.com",
            "viewer_url": "https://view.mysyke.com",
            "key_b64url": "leakedkey",
        },
        home=home,
        local_only=False,
    )
    assert downgraded_by_src["local_only"] is True
    assert downgraded_by_src["space_id"] == "vault"
    assert "relay_url" not in downgraded_by_src
    assert "key_b64url" not in downgraded_by_src
    assert "https://view.mysyke.com" not in downgraded_by_src["viewer_url"]

    # Attempt downgrade by same id even with a moved source_path
    downgraded_by_id = upsert_pin(
        {
            "id": "workpin12345",
            "page_rev": 3,
            "title": "Attempt Downgrade By ID",
            "source_path": str(pub_dir / "moved.html"),
            "relay_url": "https://relay.example.com",
            "viewer_url": "https://view.mysyke.com",
            "key_b64url": "leakedkey2",
        },
        home=home,
        local_only=False,
    )
    assert downgraded_by_id["local_only"] is True
    assert downgraded_by_id["space_id"] == "vault"
    assert "relay_url" not in downgraded_by_id
    assert "key_b64url" not in downgraded_by_id

    # update_pin_if_unchanged also enforces monotonic local_only
    ok = update_pin_if_unchanged(
        "workpin12345",
        3,
        {
            "id": "workpin12345",
            "page_rev": 4,
            "title": "Refresh Downgrade Attempt",
            "source_path": str(pub_dir / "moved.html"),
            "local_only": False,
            "relay_url": "https://relay.example.com",
            "viewer_url": "https://view.mysyke.com",
            "key_b64url": "leakedkey3",
        },
        home=home,
    )
    assert ok is True
    reloaded = next(p for p in load_pins(home=home) if p["id"] == "workpin12345")
    assert reloaded["local_only"] is True
    assert "relay_url" not in reloaded
    assert "key_b64url" not in reloaded


# ── 2. Bundler cross-boundary asset wall ─────────────────────────────────────


def test_bundle_refuses_inlining_local_only_space_assets_into_non_local_page(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    proj = tmp_path / "project"
    secret = proj / "secret_vault"
    secret.mkdir(parents=True)
    add_space("secret", [str(secret)], name="Secret Vault", local_only=True, home=home)

    (secret / "secret.css").write_text("body { color: red; }", encoding="utf-8")
    (secret / "secret.js").write_text("console.log('secret');", encoding="utf-8")
    (secret / "diagram.svg").write_text("<svg></svg>", encoding="utf-8")
    (secret / "bg.png").write_bytes(b"\x89PNG\r\n\x1a\n")

    # 1. CSS <link> cross-boundary pull
    html_css = proj / "css_pull.html"
    html_css.write_text(
        '<html><head><link rel="stylesheet" href="./secret_vault/secret.css"></head><body>x</body></html>',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Refusing to inline local_only Space asset"):
        bundle_html_file(html_css, inline_external_fonts=False, home=home)

    # 2. <script src> cross-boundary pull
    html_js = proj / "js_pull.html"
    html_js.write_text(
        '<html><body><script src="./secret_vault/secret.js"></script></body></html>',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Refusing to inline local_only Space asset"):
        bundle_html_file(html_js, inline_external_fonts=False, home=home)

    # 3. <img src> cross-boundary pull
    html_img = proj / "img_pull.html"
    html_img.write_text(
        '<html><body><img src="./secret_vault/diagram.svg"></body></html>',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Refusing to inline local_only Space asset"):
        bundle_html_file(html_img, inline_external_fonts=False, home=home)

    # 4. Inline <style> url(...) cross-boundary pull
    html_style = proj / "style_pull.html"
    html_style.write_text(
        "<html><head><style>body { background: url(./secret_vault/bg.png); }</style></head><body>x</body></html>",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Refusing to inline local_only Space asset"):
        bundle_html_file(html_style, inline_external_fonts=False, home=home)

    # 5. Local-only page CAN inline assets inside its own local_only Space
    own_html = secret / "index.html"
    own_html.write_text(
        '<html><head><title>Vault Index</title><link rel="stylesheet" href="./secret.css"></head>'
        '<body><img src="./diagram.svg"></body></html>',
        encoding="utf-8",
    )
    bundled = bundle_html_file(own_html, inline_external_fonts=False, home=home)
    assert bundled.local_only is True
    assert bundled.space_id == "secret"
    assert bundled.inlined_local_assets == 2
    assert "color: red" in bundled.html

    # 6. Cross-local_only Space asset pull is also refused
    nested_other = secret / "other_vault"
    nested_other.mkdir()
    (nested_other / "other.js").write_text("console.log('other');", encoding="utf-8")
    add_space("other-secret", [str(nested_other)], name="Other", local_only=True, home=home)
    cross_local = secret / "cross.html"
    cross_local.write_text(
        '<html><body><script src="./other_vault/other.js"></script></body></html>',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Refusing to inline local_only Space asset"):
        bundle_html_file(cross_local, inline_external_fonts=False, home=home)


# ── 3. CLI page save & refresh_modified_saved_pages isolation ────────────────


def test_cli_page_save_and_refresh_local_only_never_uploads_or_broadcasts(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    home = Path.home()
    _setup_paired_mesh(home)

    vault = tmp_path / "client-nda"
    vault.mkdir()
    add_space("nda", [str(vault)], name="Client NDA", local_only=True, home=home)

    page_file = vault / "brief.html"
    page_file.write_text(
        "<html><head><title>NDA Brief</title></head><body>Confidential v1</body></html>",
        encoding="utf-8",
    )

    runner = CliRunner()

    with (
        patch(
            "syke.cli_commands.page.BlossomClient.upload_blob",
            side_effect=AssertionError(
                "BlossomClient.upload_blob must NEVER be called for local_only"
            ),
        ),
        patch(
            "syke.cli_commands.page.queue_envelope_to_peers",
            side_effect=AssertionError(
                "queue_envelope_to_peers must NEVER be called for local_only"
            ),
        ),
    ):
        # 1. --direct-key is refused on local_only even when not in agent env
        with patch("syke.cli_commands.page._is_agent_env", return_value=False):
            dk_res = runner.invoke(cli, ["page", "save", str(page_file), "--direct-key", "--json"])
        assert dk_res.exit_code != 0
        dk_payload = json.loads(dk_res.output)
        assert dk_payload["ok"] is False
        assert dk_payload["local_only"] is True

        # 2. Default local_only page save succeeds strictly locally
        save_res = runner.invoke(cli, ["page", "save", str(page_file), "--json"])
        assert save_res.exit_code == 0, save_res.output
        saved = json.loads(save_res.output)
        assert saved["ok"] is True
        assert saved["local_only"] is True
        assert saved["space_id"] == "nda"
        assert saved["local_url"].startswith("http://127.0.0.1:")
        assert f"/#page={saved['id']}" in saved["local_url"]
        assert "page_url" not in saved

        local_snapshot = Path(saved["local_html_path"])
        assert local_snapshot.is_file()
        assert (
            local_snapshot == (home / ".syke" / "pages" / "local" / f"{saved['id']}.html").resolve()
        )
        assert "Confidential v1" in local_snapshot.read_text(encoding="utf-8")

        # 3. page list marks local_only and never exposes a cloud viewer URL
        list_res = runner.invoke(cli, ["page", "list", "--json"])
        assert list_res.exit_code == 0, list_res.output
        listed = json.loads(list_res.output)
        assert len(listed) == 1
        assert listed[0]["id"] == saved["id"]
        assert listed[0]["local_only"] is True
        assert listed[0]["space_id"] == "nda"
        assert "view.mysyke.com" not in listed[0]["page_url"]

        # 4. Modifying file on disk triggers local-only refresh (NO Blossom, NO peer broadcast)
        page_file.write_text(
            "<html><head><title>NDA Brief</title></head><body>Confidential v2</body></html>",
            encoding="utf-8",
        )
        past_ts = time.time() - 20.0
        os.utime(page_file, (past_ts, past_ts))
        pin = load_pins(home=home)[0]
        pin["source_mtime_ns"] = int((past_ts - 5.0) * 1e9)
        upsert_pin(pin, home=home)

        from syke.cli_commands.page import refresh_modified_saved_pages

        refreshed = refresh_modified_saved_pages(home=home, debounce_s=10.0)
        assert refreshed == 1
        pin_v2 = load_pins(home=home)[0]
        assert pin_v2["page_rev"] == 2
        assert pin_v2["local_only"] is True
        assert "relay_url" not in pin_v2
        assert "Confidential v2" in local_snapshot.read_text(encoding="utf-8")

        # 5. Monotonic wall: even if Space is removed, re-saving STILL refuses cloud upload!
        assert remove_space("nda", home=home) is True
        resave_res = runner.invoke(cli, ["page", "save", str(page_file), "--json"])
        assert resave_res.exit_code == 0, resave_res.output
        resaved = json.loads(resave_res.output)
        assert resaved["local_only"] is True
        assert resaved["id"] == saved["id"]
        assert resaved["page_rev"] == 3

        # 6. page remove deletes pin & local snapshot with zero Blossom/peer calls
        rem_res = runner.invoke(cli, ["page", "remove", saved["id"], "--json"])
        assert rem_res.exit_code == 0, rem_res.output
        rem_payload = json.loads(rem_res.output)
        assert rem_payload["ok"] is True
        assert rem_payload["remote_deleted"] is False
        assert rem_payload["peers_notified"] == 0
        assert not local_snapshot.exists()

    # Zero outbound envelopes ever queued to peers
    assert NetOutboxDB(home=home).pending_outbox() == []


def test_cli_page_save_blocks_symlink_into_local_only_space(tmp_path: Path) -> None:
    home = Path.home()
    vault = tmp_path / "vault"
    outside = tmp_path / "outside"
    vault.mkdir()
    outside.mkdir()
    add_space("vault", [str(vault)], local_only=True, home=home)

    target = vault / "secret.html"
    target.write_text("<html><body>Top Secret</body></html>", encoding="utf-8")
    link = outside / "innocent.html"
    link.symlink_to(target)

    runner = CliRunner()
    with patch(
        "syke.cli_commands.page.BlossomClient.upload_blob",
        side_effect=AssertionError("Must never upload symlink into local_only space"),
    ):
        res = runner.invoke(cli, ["page", "save", str(link), "--json"])
    assert res.exit_code != 0
    payload = json.loads(res.output)
    assert payload["ok"] is False


def test_cli_page_save_blocks_cross_boundary_asset_and_refresh_respects_new_local_space(
    tmp_path: Path,
) -> None:
    home = Path.home()
    _setup_paired_mesh(home)

    proj = tmp_path / "proj"
    secret = proj / "secret"
    secret.mkdir(parents=True)
    add_space("secret", [str(secret)], local_only=True, home=home)

    (secret / "leak.js").write_text("console.log('confidential');", encoding="utf-8")
    outer_html = proj / "outer.html"
    outer_html.write_text(
        '<html><body><script src="./secret/leak.js"></script></body></html>',
        encoding="utf-8",
    )

    runner = CliRunner()
    with patch(
        "syke.cli_commands.page.BlossomClient.upload_blob",
        side_effect=AssertionError("Must never upload page pulling local_only asset"),
    ):
        res = runner.invoke(cli, ["page", "save", str(outer_html), "--no-fonts", "--json"])
    assert res.exit_code == 1
    err_payload = json.loads(res.output)
    assert err_payload["ok"] is False
    assert "local_only" in err_payload["error"]

    # Unmigrated pin whose source_path is now inside a local_only Space MUST NOT upload on refresh!
    later_vault = tmp_path / "later-vault"
    later_vault.mkdir()
    vault_html = later_vault / "notes.html"
    vault_html.write_text("<html><head><title>Notes</title></head><body>v1</body></html>")
    past_ts = time.time() - 25.0
    upsert_pin(
        {
            "id": "laterpin1234",
            "page_rev": 1,
            "title": "Notes",
            "source_path": str(vault_html.resolve()),
            "source_mtime_ns": int((past_ts - 10.0) * 1e9),
            "sha256": "d" * 64,
            "relay_url": "https://relay.example.com",
            "viewer_url": "https://view.mysyke.com",
            "key_b64url": "oldkey",
        },
        home=home,
    )
    add_space("later", [str(later_vault)], local_only=True, home=home)
    vault_html.write_text("<html><head><title>Notes</title></head><body>v2 secret</body></html>")
    os.utime(vault_html, (past_ts, past_ts))

    from syke.cli_commands.page import refresh_modified_saved_pages

    with (
        patch(
            "syke.cli_commands.page.BlossomClient.upload_blob",
            side_effect=AssertionError("Must never upload newly local_only pin on refresh"),
        ),
        patch(
            "syke.cli_commands.page.queue_envelope_to_peers",
            side_effect=AssertionError("Must never broadcast newly local_only pin on refresh"),
        ),
    ):
        refreshed = refresh_modified_saved_pages(home=home, debounce_s=10.0)

    assert refreshed == 1
    updated = next(p for p in load_pins(home=home) if p["id"] == "laterpin1234")
    assert updated["local_only"] is True
    assert updated["space_id"] == "later"
    assert "relay_url" not in updated
    assert "key_b64url" not in updated
    assert Path(updated["local_html_path"]).is_file()
    assert "v2 secret" in Path(updated["local_html_path"]).read_text(encoding="utf-8")
    assert NetOutboxDB(home=home).pending_outbox() == []


# ── 4. Block `syke record --share` on local_only Spaces ──────────────────────


def test_record_blocks_share_in_local_only_space_and_allows_local_record(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    home = Path.home()
    _setup_paired_mesh(home)

    local_dir = tmp_path / "private-client"
    synced_dir = tmp_path / "open-project"
    local_dir.mkdir()
    synced_dir.mkdir()

    add_space("priv", [str(local_dir)], name="Private Client", local_only=True, home=home)
    add_space("open", [str(synced_dir)], name="Open Project", local_only=False, home=home)

    runner = CliRunner()

    # 1. Inside local_only $PWD: --share MUST fail closed with non-zero exit
    monkeypatch.chdir(local_dir)
    res_blocked = runner.invoke(
        cli, ["--user", "test", "record", "confidential milestone", "--share", "--json"]
    )
    assert res_blocked.exit_code != 0
    blocked_payload = json.loads(res_blocked.output)
    assert blocked_payload["ok"] is False
    assert blocked_payload["local_only"] is True
    assert blocked_payload["space_id"] == "priv"
    assert NetOutboxDB(home=home).pending_outbox() == []

    # 2. Attempting to bypass local_only $PWD by passing --space open --share MUST still fail closed
    res_bypass = runner.invoke(
        cli,
        ["--user", "test", "record", "bypass attempt", "--space", "open", "--share", "--json"],
    )
    assert res_bypass.exit_code != 0
    assert NetOutboxDB(home=home).pending_outbox() == []

    # 3. Without --share inside local_only $PWD: succeeds locally
    res_local = runner.invoke(cli, ["--user", "test", "record", "local only decision", "--json"])
    assert res_local.exit_code == 0, res_local.output
    local_payload = json.loads(res_local.output)
    assert local_payload["ok"] is True
    assert local_payload["shared"] is False
    assert local_payload["space_id"] == "priv"
    assert local_payload["local_only"] is True
    assert NetOutboxDB(home=home).pending_outbox() == []

    # 4. Outside local_only $PWD, passing --space priv --share MUST fail closed
    monkeypatch.chdir(synced_dir)
    res_explicit = runner.invoke(
        cli,
        [
            "--user",
            "test",
            "record",
            "explicit local share",
            "--space",
            "priv",
            "--share",
            "--json",
        ],
    )
    assert res_explicit.exit_code != 0
    assert NetOutboxDB(home=home).pending_outbox() == []

    # 5. Inside regular synced Space: --share succeeds and queues peer/note
    async def _noop_drain():
        return None

    with patch("syke.net.sync.drain_outbox_only", side_effect=_noop_drain):
        res_ok = runner.invoke(
            cli, ["--user", "test", "record", "public milestone", "--share", "--json"]
        )
    assert res_ok.exit_code == 0, res_ok.output
    ok_payload = json.loads(res_ok.output)
    assert ok_payload["ok"] is True
    assert ok_payload["shared"] is True
    assert ok_payload["space_id"] == "open"
    assert ok_payload["local_only"] is False
    assert ok_payload["peers_notified"] == 1
    assert len(NetOutboxDB(home=home).pending_outbox()) == 1

    # 6. --jsonl --share inside local_only $PWD also fails closed before admitting anything
    monkeypatch.chdir(local_dir)
    res_jsonl_blocked = runner.invoke(
        cli,
        ["--user", "test", "record", "--jsonl", "--share", "--json"],
        input='{"note":"secret jsonl"}\n',
    )
    assert res_jsonl_blocked.exit_code != 0
    assert json.loads(res_jsonl_blocked.output)["local_only"] is True
    assert len(NetOutboxDB(home=home).pending_outbox()) == 1


# ── 5. $PWD Hook Scoping across AGY, Claude Code, and Codex ──────────────────


def test_session_start_hooks_scope_by_cwd_and_omit_mesh_for_local_only(tmp_path: Path) -> None:
    fake_home = tmp_path / "u"
    (fake_home / ".gemini" / "config").mkdir(parents=True)
    (fake_home / ".claude" / "skills").mkdir(parents=True)
    (fake_home / ".codex" / "skills").mkdir(parents=True)
    ws = fake_home / ".syke" / "workspace"
    ws.mkdir(parents=True)
    (ws / "MEMEX.md").write_text("# MEMEX\nCore active context.\n", encoding="utf-8")

    # Configure paired peer so <syke_mesh> would normally be emitted
    _setup_paired_mesh(fake_home)

    # Create two spaces: one regular synced Space, one local_only Space
    regular_root = tmp_path / "repos" / "synced-app"
    local_root = tmp_path / "repos" / "secret-client"
    unmatched_root = tmp_path / "repos" / "other"
    regular_root.mkdir(parents=True)
    local_root.mkdir(parents=True)
    unmatched_root.mkdir(parents=True)

    add_space(
        "synced-app", [str(regular_root)], name="Synced App", local_only=False, home=fake_home
    )
    add_space("secret", [str(local_root)], name="Secret Client", local_only=True, home=fake_home)

    # Write Space MEMEX files
    reg_memex = ws / "memex" / "spaces" / "synced-app.md"
    reg_memex.parent.mkdir(parents=True, exist_ok=True)
    reg_memex.write_text("Synced App specific roadmap.\n", encoding="utf-8")

    loc_memex = ws / "spaces" / "secret" / "MEMEX.md"
    loc_memex.parent.mkdir(parents=True, exist_ok=True)
    loc_memex.write_text("Top secret client architecture.\n", encoding="utf-8")

    install_harness_integrations(_get_skill_content(), home=fake_home)

    agy_hook = (
        fake_home / ".gemini" / "config" / "plugins" / "syke" / "scripts" / "session_start.py"
    )
    claude_hook = fake_home / ".syke" / "hooks" / "claude_session_start.py"
    codex_hook = fake_home / ".syke" / "hooks" / "codex_session_start.py"

    def _run_hook(script: Path, cwd_arg: Path, *, stdin_cwd: bool = True) -> str:
        payload = json.dumps({"cwd": str(cwd_arg)}) if stdin_cwd else "{}"
        proc = subprocess.run(
            [sys.executable, str(script)],
            input=payload,
            cwd=str(cwd_arg if not stdin_cwd else unmatched_root),
            env={"HOME": str(fake_home), "PATH": ""},
            capture_output=True,
            text=True,
            check=True,
        )
        if script == agy_hook:
            return json.loads(proc.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
        if script == claude_hook:
            return json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]
        return proc.stdout

    for script in (agy_hook, claude_hook, codex_hook):
        # Case A: Unmatched CWD -> 100% existing behavior (core MEMEX + <syke_mesh>)
        out_default = _run_hook(script, unmatched_root)
        assert '<syke_memex source="~/.syke/workspace/MEMEX.md">' in out_default
        assert "Core active context." in out_default
        assert "<syke_mesh " in out_default
        assert "Top secret client architecture." not in out_default

        # Case B: Regular Space CWD -> <syke_memex space="synced-app"> + core + space MEMEX + <syke_mesh>
        out_reg = _run_hook(script, regular_root)
        assert '<syke_memex space="synced-app">' in out_reg
        assert "Core active context." in out_reg
        assert "Synced App specific roadmap." in out_reg
        assert "<syke_mesh " in out_reg
        assert "Top secret client architecture." not in out_reg

        # Case C: local_only Space CWD -> <syke_memex space="secret"> + core + space MEMEX, ZERO <syke_mesh>!
        out_loc = _run_hook(script, local_root)
        assert '<syke_memex space="secret">' in out_loc
        assert "Core active context." in out_loc
        assert "Top secret client architecture." in out_loc
        assert "<syke_mesh" not in out_loc
        assert "--on <peer>" not in out_loc

        # Also works when cwd comes from os.getcwd() (no cwd in stdin JSON)
        out_loc_cwd = _run_hook(script, local_root, stdin_cwd=False)
        assert '<syke_memex space="secret">' in out_loc_cwd
        assert "<syke_mesh" not in out_loc_cwd

    # Case D: Symlinked Space MEMEX is ignored (never read!)
    bait_file = tmp_path / "host_secret.txt"
    bait_file.write_text("SYMLINK_LEAK_SENTINEL", encoding="utf-8")
    loc_memex.unlink()
    loc_memex.symlink_to(bait_file)

    out_sym = _run_hook(agy_hook, local_root)
    assert "SYMLINK_LEAK_SENTINEL" not in out_sym
    assert "<syke_mesh" not in out_sym


# ── 6. CLI `syke setup spaces` under 8-verb wheel ────────────────────────────


def test_cli_setup_spaces_lifecycle_and_pin_migration(tmp_path: Path) -> None:
    # 8-verb wheel invariant untouched
    assert len(PRIMARY_COMMANDS) == 8

    home = Path.home()
    work_root = tmp_path / "acme-corp"
    sub_dir = work_root / "backend"
    sub_dir.mkdir(parents=True)

    # Pre-existing cloud pin inside work_root
    existing_html = sub_dir / "arch.html"
    existing_html.write_text("<html><body>Arch</body></html>", encoding="utf-8")
    upsert_pin(
        {
            "id": "archpin99999",
            "page_rev": 1,
            "title": "Arch",
            "source_path": str(existing_html.resolve()),
            "sha256": "c" * 64,
            "relay_url": "https://relay.example.com",
            "viewer_url": "https://view.mysyke.com",
            "key_b64url": "oldkey",
        },
        home=home,
    )

    runner = CliRunner()

    # Empty list
    res_empty = runner.invoke(cli, ["setup", "spaces", "list", "--json"])
    assert res_empty.exit_code == 0, res_empty.output
    assert json.loads(res_empty.output)["spaces"] == []

    # Add --local space -> automatically migrates existing pin!
    res_add = runner.invoke(
        cli,
        [
            "setup",
            "spaces",
            "add",
            "acme",
            str(work_root),
            "--name",
            "Acme Corp",
            "--local",
            "--json",
        ],
    )
    assert res_add.exit_code == 0, res_add.output
    added = json.loads(res_add.output)
    assert added["ok"] is True
    assert added["space"]["id"] == "acme"
    assert added["space"]["name"] == "Acme Corp"
    assert added["space"]["local_only"] is True
    assert added["migrated_pins"] == 1

    pin_after = load_pins(home=home)[0]
    assert pin_after["local_only"] is True
    assert pin_after["space_id"] == "acme"
    assert "relay_url" not in pin_after
    assert "key_b64url" not in pin_after

    # Check subdirectory resolves to acme
    res_chk = runner.invoke(cli, ["setup", "spaces", "check", str(sub_dir), "--json"])
    assert res_chk.exit_code == 0, res_chk.output
    chk = json.loads(res_chk.output)
    assert chk["matched"] is True
    assert chk["local_only"] is True
    assert chk["space"]["id"] == "acme"

    # List returns acme
    res_list = runner.invoke(cli, ["setup", "spaces", "list", "--json"])
    assert res_list.exit_code == 0
    assert [s["id"] for s in json.loads(res_list.output)["spaces"]] == ["acme"]

    # Remove acme
    res_rm = runner.invoke(cli, ["setup", "spaces", "remove", "acme", "--json"])
    assert res_rm.exit_code == 0, res_rm.output
    assert json.loads(res_rm.output)["removed"] == "acme"
    assert load_spaces(home=home).spaces == ()

    # Removing missing space fails cleanly
    res_rm2 = runner.invoke(cli, ["setup", "spaces", "remove", "acme", "--json"])
    assert res_rm2.exit_code != 0


# ── 7. peer/note and peer/card local_only exclusion ──────────────────────────


def test_runtime_excludes_local_only_spaces_from_peer_card_and_memex_mirror(
    tmp_path: Path,
) -> None:
    from nostr_sdk import Event

    from syke.net.protocol import unwrap_gift_wrap

    home = tmp_path / "node_a"
    peer_keys = _setup_paired_mesh(home)

    secret_root = tmp_path / "stealth-project"
    secret_root.mkdir()
    add_space(
        "work",
        [str(secret_root)],
        name="Project Nebula",
        local_only=True,
        home=home,
    )

    ws = home / ".syke" / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "MEMEX.md").write_text(
        "\n".join(
            [
                "# MEMEX [120 / 2,000 tokens · 6% · o200k_base]",
                "",
                "## Active Projects",
                "- **Syke Mesh** — peer sync hardening",
                "- **Network Stack** — relay keepalive",
                "- **Project Nebula** — confidential client launch",
                "- **Work** — quarterly private review",
                f"- **Internal** — notes in {secret_root}/docs",
                "- **Stealth-Project** — repo cleanup",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    def _unwrapped_outbox() -> list[dict]:
        out = []
        for item in NetOutboxDB(home=home).pending_outbox():
            _sender, env = unwrap_gift_wrap(peer_keys, Event.from_json(item["event_json"]))
            out.append(env)
        return out

    # 1. peer/card never regex-scrapes MEMEX.md or leaks local_only Space names
    rt = SykeNetRuntime(user_id="u1", home=home)
    rt._queue_local_peer_card()
    cards = [env for env in _unwrapped_outbox() if env["type"] == "peer/card"]
    assert len(cards) == 1
    assert cards[0]["payload"]["active_projects"] == []
    assert "Nebula" not in json.dumps(cards[0])
    assert "stealth-project" not in json.dumps(cards[0]).lower()

    # 2. compute_local_evidence_watermark & emit_post_synthesis_peer_note exclude local_only rows
    class _FakeDB:
        def __init__(self, path: Path) -> None:
            self.conn = sqlite3.connect(str(path))
            self.conn.execute(
                "CREATE TABLE memories (id TEXT, content TEXT, created_at TEXT, updated_at TEXT)"
            )
            self.conn.commit()

    db = _FakeDB(tmp_path / "syke.db")
    # Insert ONLY local_only memories first -> must emit NOTHING even though MEMEX.md exists!
    db.conn.execute(
        "INSERT INTO memories VALUES (?, ?, ?, ?)",
        (
            "mem-nebula",
            "Deployed Project Nebula milestone",
            "2026-12-19 10:00:00",
            "2026-12-19 10:00:00",
        ),
    )
    db.conn.execute(
        "INSERT INTO memories VALUES (?, ?, ?, ?)",
        (
            "mem-path",
            f"Edited {secret_root}/schema.sql for audit",
            "2026-12-19 10:05:00",
            "2026-12-19 10:05:00",
        ),
    )
    db.conn.execute(
        "INSERT INTO memories VALUES (?, ?, ?, ?)",
        (
            "work-id-hit",
            "Private quarterly board notes",
            "2026-12-19 10:06:00",
            "2026-12-19 10:06:00",
        ),
    )
    db.conn.commit()

    wm_empty, sum_empty = compute_local_evidence_watermark(db, "u1", home=home)
    assert wm_empty == ""
    assert sum_empty == ""
    assert emit_post_synthesis_peer_note(db, "u1", {"status": "completed"}, home=home) is False
    assert [env for env in _unwrapped_outbox() if env["type"] == "peer/note"] == []

    # Add a normal non-local memory -> mirrors scrubbed MEMEX.md with zero local_only lines!
    db.conn.execute(
        "INSERT INTO memories VALUES (?, ?, ?, ?)",
        (
            "mem-syke",
            "Completed Syke network transport upgrade",
            "2026-12-19 10:10:00",
            "2026-12-19 10:10:00",
        ),
    )
    db.conn.commit()

    wm1, sum1 = compute_local_evidence_watermark(db, "u1", home=home)
    assert wm1
    assert "Syke Mesh" in sum1
    assert "Network Stack" in sum1  # "work" must not falsely strip "Network"
    assert "Nebula" not in sum1
    assert "stealth-project" not in sum1.lower()
    assert "quarterly private review" not in sum1.lower()

    assert emit_post_synthesis_peer_note(db, "u1", {"status": "completed"}, home=home) is True
    notes_queued = [env for env in _unwrapped_outbox() if env["type"] == "peer/note"]
    assert len(notes_queued) == 1
    assert notes_queued[0]["payload"]["topic"] == "memex"
    assert "Syke Mesh" in notes_queued[0]["payload"]["summary"]
    assert "Nebula" not in notes_queued[0]["payload"]["summary"]

    # Adding ANOTHER local_only memory MUST NOT change the watermark or emit a second peer/note!
    db.conn.execute(
        "INSERT INTO memories VALUES (?, ?, ?, ?)",
        (
            "mem-nebula-2",
            "Project Nebula secret pricing tier finalized",
            "2026-12-19 10:20:00",
            "2026-12-19 10:20:00",
        ),
    )
    db.conn.commit()

    wm2, sum2 = compute_local_evidence_watermark(db, "u1", home=home)
    assert wm2 == wm1
    assert sum2 == sum1
    assert emit_post_synthesis_peer_note(db, "u1", {"status": "completed"}, home=home) is False
    notes_queued = [env for env in _unwrapped_outbox() if env["type"] == "peer/note"]
    assert len(notes_queued) == 1
    db.conn.close()


# ── 8. backfill_cards_to_peers local_only Space Safeguard ────────────────────


def test_backfill_cards_skips_local_only_flag_and_local_only_space_paths(tmp_path: Path) -> None:
    """local_only pins (explicit flag or source_path in local_only Space) NEVER backfill."""
    ensure_owner_host_initialized(home=tmp_path)
    owner = load_or_create_owner_identity(home=tmp_path)
    peer_pk = Keys.generate().public_key().to_hex()
    cert = sign_device_cert(owner, device_pubkey_hex=peer_pk, device_name="Phone", device_os="iOS")
    register_paired_peer(
        peer_pubkey=peer_pk,
        peer_name="Phone",
        peer_os="iOS",
        cert_json=cert,
        home=tmp_path,
    )

    vault_dir = tmp_path / "vault_space"
    public_dir = tmp_path / "public_pages"
    vault_dir.mkdir()
    public_dir.mkdir()
    add_space("vault", [str(vault_dir)], name="Vault", local_only=True, home=tmp_path)

    now = int(time.time())
    # 1. Normal shareable pin -> MUST backfill
    upsert_pin(
        {
            "id": "pin-public",
            "title": "Public Report",
            "source_path": str(public_dir / "report.html"),
            "source_machine": "workstation",
            "sha256": "1" * 64,
            "relay_url": "https://relay.mysyke.com",
            "key_b64url": "k_public",
            "expires_at": now + 3600,
        },
        home=tmp_path,
    )
    # 2. Explicit local_only=True pin -> MUST NOT backfill
    upsert_pin(
        {
            "id": "pin-flag-local",
            "title": "Flagged Local Only",
            "source_path": str(public_dir / "flagged.html"),
            "source_machine": "workstation",
            "sha256": "2" * 64,
            "relay_url": "https://relay.mysyke.com",
            "key_b64url": "k_flag",
            "local_only": True,
            "expires_at": now + 3600,
        },
        home=tmp_path,
    )
    # 3. Path inside local_only Space (even without explicit local_only flag) -> MUST NOT backfill
    upsert_pin(
        {
            "id": "pin-path-local",
            "title": "Vault Secret HTML",
            "source_path": str(vault_dir / "secret.html"),
            "source_machine": "workstation",
            "sha256": "3" * 64,
            "relay_url": "https://relay.mysyke.com",
            "key_b64url": "k_path",
            "expires_at": now + 3600,
        },
        home=tmp_path,
    )

    queued = backfill_cards_to_peers(target_pubkeys=[peer_pk], home=tmp_path)
    assert queued == 1
    assert len(NetOutboxDB(home=tmp_path).pending_outbox()) == 1


# ── 9. Daemon record_admit IPC & synthesis incoming records local_only walls ─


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

    sock_dir = Path("/tmp") / f"syke-sp-{os.getpid()}-{os.urandom(3).hex()}"
    sock_dir.mkdir(mode=0o700, exist_ok=True)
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
