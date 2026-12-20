"""Self-hosted relay: `syke setup relay id|use|check`, honest unpaired defaults, public URL moves."""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from click.testing import CliRunner

from syke.cli_support.discovery import build_orientation_payload, search_capabilities
from syke.entrypoint import cli
from syke.net.keys import (
    DEFAULT_PUBLIC_URL,
    DEFAULT_RELAY_URL,
    NetworkConfig,
    is_relay_configured,
    load_network_config,
    load_or_create_owner_identity,
    save_network_config,
)
from syke.pages.store import load_pins


class _MockRelay:
    """Blossom-shaped relay: /healthz, HEAD+PUT /upload gated on the signed Nostr pubkey."""

    def __init__(self, *, allowed: set[str] | None = None, owner_count: int = 1) -> None:
        self.allowed = allowed
        self.owner_count = owner_count
        self.store: dict[str, bytes] = {}
        relay = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def _signer(self) -> str:
                raw = self.headers.get("Authorization", "")
                if not raw.startswith("Nostr "):
                    return ""
                event = json.loads(base64.b64decode(raw[len("Nostr ") :]))
                return str(event.get("pubkey") or "")

            def _deny(self) -> bool:
                if relay.allowed is None or self._signer() in relay.allowed:
                    return False
                self.send_response(403)
                self.send_header("X-Reason", "restricted: pubkey not allowlisted")
                self.end_headers()
                return True

            def do_GET(self) -> None:  # noqa: N802
                if self.path != "/healthz":
                    self.send_response(404)
                    self.end_headers()
                    return
                body = json.dumps(
                    {"ok": True, "version": "test", "owner_count": relay.owner_count}
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_HEAD(self) -> None:  # noqa: N802
                if self.path == "/upload" and not self._deny():
                    self.send_response(200)
                    self.end_headers()

            def do_PUT(self) -> None:  # noqa: N802
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                if self.path != "/upload" or self._deny():
                    return
                sha = hashlib.sha256(body).hexdigest()
                relay.store[sha] = body
                out = json.dumps({"sha256": sha, "size": len(body)}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        self._srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._srv.server_address[1]}"
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("SYKE_RELAY_URL", raising=False)
    monkeypatch.delenv("SYKE_VIEWER_URL", raising=False)
    return Path(os.environ["HOME"])


@pytest.fixture
def mock_relay() -> Iterator[_MockRelay]:
    relay = _MockRelay()
    yield relay
    relay.close()


def _run(*argv: str) -> tuple[int, str]:
    res = CliRunner().invoke(cli, list(argv))
    return res.exit_code, res.output


def _run_json(*argv: str) -> tuple[int, dict]:
    code, out = _run(*argv)
    return code, json.loads(out)


def _net_dir(home: Path) -> Path:
    return home / ".syke" / "network"


def _write_page(tmp_path: Path, body: str = "Hello") -> Path:
    page = tmp_path / "plan.html"
    page.write_text(f"<html><head><title>Plan</title></head><body>{body}</body></html>")
    return page


def test_is_relay_configured_counts_env_config_and_paired_devices(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    net = _net_dir(home)
    assert is_relay_configured() is False

    net.mkdir(parents=True)
    (net / "config.json").write_text(json.dumps({"relay_url": "  "}))
    assert is_relay_configured() is False

    (net / "config.json").unlink()
    (net / "devices.json").write_text("{}")
    assert is_relay_configured() is True, "already-paired machines have devices.json only"

    (net / "devices.json").unlink()
    (net / "config.json").write_text(json.dumps({"relay_url": "https://relay.example.com"}))
    assert is_relay_configured() is True

    (net / "config.json").unlink()
    monkeypatch.setenv("SYKE_RELAY_URL", "https://relay.example.com")
    assert is_relay_configured() is True


def test_relay_id_creates_owner_key_once_and_prints_env_line(home: Path) -> None:
    code, first = _run_json("setup", "relay", "id", "--json")
    assert code == 0
    pk = first["owner_pubkey"]
    assert first["created"] is True
    assert len(pk) == 64 and int(pk, 16) >= 0
    assert first["env"] == f"SYKE_OWNER_PUBKEYS={pk}"
    assert first["guide_url"].endswith("/deploy/relay")

    code, second = _run_json("setup", "relay", "id", "--json")
    assert code == 0
    assert second == {**first, "created": False}

    code, text = _run("setup", "relay", "id")
    assert code == 0
    assert f"  SYKE_OWNER_PUBKEYS={pk}\n" in text, "env line must stay on one copyable line"


def test_relay_id_reuses_existing_owner_key(home: Path) -> None:
    owner = load_or_create_owner_identity()
    code, payload = _run_json("setup", "relay", "id", "--json")
    assert code == 0
    assert payload["owner_pubkey"] == owner.pubkey_hex
    assert payload["created"] is False


def test_relay_use_normalizes_url_and_moves_derived_public_url(home: Path) -> None:
    code, payload = _run_json(
        "setup", "relay", "use", "wss://relay.example.com/", "--no-check", "--json"
    )
    assert code == 0
    assert payload["relay_url"] == "https://relay.example.com"
    assert payload["public_url"] == "https://relay.example.com/public"
    assert "check" not in payload
    assert is_relay_configured() is True
    cfg = load_network_config()
    assert (cfg.relay_url, cfg.public_url) == (
        "https://relay.example.com",
        "https://relay.example.com/public",
    )

    _run_json("setup", "relay", "use", "https://relay2.example.com", "--no-check", "--json")
    assert load_network_config().public_url == "https://relay2.example.com/public"

    _run_json(
        "setup",
        "relay",
        "use",
        "https://relay2.example.com",
        "--public-url",
        "https://pages.example.com/",
        "--viewer",
        "https://view.example.com",
        "--no-check",
        "--json",
    )
    _run_json("setup", "relay", "use", "https://relay3.example.com", "--no-check", "--json")
    cfg = load_network_config()
    assert cfg.public_url == "https://pages.example.com", "a custom public URL is never overwritten"
    assert cfg.viewer_url == "https://view.example.com"

    code, out = _run("setup", "relay", "use", "relay.example.com", "--no-check")
    assert code != 0
    assert "must start with" in out


def test_relay_use_preserves_backup_relays_and_lan_peers(home: Path) -> None:
    save_network_config(
        NetworkConfig(
            relay_url=DEFAULT_RELAY_URL,
            backup_relays=("https://backup.example.com",),
            lan_peers=("http://192.168.1.20:7777",),
        )
    )
    _run_json("setup", "relay", "use", "https://relay.example.com", "--no-check", "--json")
    cfg = load_network_config()
    assert cfg.backup_relays == ("https://backup.example.com",)
    assert cfg.lan_peers == ("http://192.168.1.20:7777",)


def test_relay_use_and_check_report_whether_relay_accepts_this_machine(
    home: Path, mock_relay: _MockRelay
) -> None:
    _, ident = _run_json("setup", "relay", "id", "--json")
    pk = ident["owner_pubkey"]
    mock_relay.allowed = {pk}

    code, payload = _run_json("setup", "relay", "use", mock_relay.url, "--json")
    assert code == 0
    check = payload["check"]
    assert check["reachable"] is True
    assert check["access"] == "authorized"
    assert check["ok"] is True
    assert check["owner_pubkey"] == pk

    code, payload = _run_json("setup", "relay", "check", "--json")
    assert code == 0
    assert payload["configured"] is True
    assert payload["relay_url"] == mock_relay.url

    mock_relay.allowed = {"f" * 64}
    code, payload = _run_json("setup", "relay", "check", "--json")
    assert code == 1
    assert payload["access"] == "restricted"
    assert "restricted" in payload["access_detail"]
    assert f"SYKE_OWNER_PUBKEYS={pk}" in payload["hint"]
    assert mock_relay.store == {}, "the access probe never writes"

    mock_relay.owner_count = 0
    code, payload = _run_json("setup", "relay", "check", "--json")
    assert code == 1
    assert "no owner key yet" in payload["hint"]


def test_relay_check_reports_unreachable_relay(home: Path) -> None:
    _run_json("setup", "relay", "use", "http://127.0.0.1:9", "--no-check", "--json")
    code, payload = _run_json("setup", "relay", "check", "--json")
    assert code == 1
    assert payload["reachable"] is False
    assert "curl http://127.0.0.1:9/healthz" in payload["hint"]


def test_relay_check_on_fresh_machine_explains_default_and_mints_nothing(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from syke.net import blossom

    monkeypatch.setattr(
        blossom.BlossomClient,
        "healthz",
        lambda self: {"ok": True, "version": "test", "owner_count": 1},
    )
    code, payload = _run_json("setup", "relay", "check", "--json")
    assert code == 1
    assert payload["configured"] is False
    assert payload["relay_url"] == DEFAULT_RELAY_URL
    assert payload["access"] == "skipped"
    assert "syke setup relay id" in payload["hint"]
    assert not (_net_dir(home) / "keys").exists()


def test_set_network_moves_derived_public_url_with_relay(home: Path) -> None:
    assert load_network_config().public_url == DEFAULT_PUBLIC_URL
    code, _ = _run("setup", "config", "set-network", "--relay", "wss://relay.example.com", "--json")
    assert code == 0
    cfg = load_network_config()
    assert cfg.relay_url == "https://relay.example.com"
    assert cfg.public_url == "https://relay.example.com/public", "no stale p.mysyke.com"

    _run("setup", "config", "set-network", "--relay", DEFAULT_RELAY_URL, "--json")
    assert load_network_config().public_url == DEFAULT_PUBLIC_URL

    _run("setup", "config", "set-network", "--public-url", "https://pages.example.com", "--json")
    _run("setup", "config", "set-network", "--relay", "https://relay.example.com", "--json")
    assert load_network_config().public_url == "https://pages.example.com"

    _run("setup", "config", "set-network", "--viewer", "https://view.example.com", "--json")
    assert load_network_config().public_url == "https://pages.example.com"


def test_page_save_without_relay_stays_local_then_uploads_once_relay_is_set(
    home: Path, tmp_path: Path, mock_relay: _MockRelay
) -> None:
    page = _write_page(tmp_path)

    code, saved = _run_json("page", "save", str(page), "--no-fonts", "--json")
    assert code == 0
    assert saved["ok"] is True
    assert saved["relay_pending"] is True
    assert "local_only" not in saved
    assert "syke setup relay id" in saved["note"]
    assert not (_net_dir(home) / "keys").exists(), "no relay means no key minted"
    assert not (_net_dir(home) / "devices.json").exists()

    code, listed = _run_json("page", "list", "--json")
    assert code == 0
    entry = next(p for p in listed if p["id"] == saved["id"])
    assert entry["relay_pending"] is True
    assert entry["relay_url"] == ""
    assert "view.mysyke.com" not in entry["page_url"]

    _run_json("setup", "relay", "use", mock_relay.url, "--no-check", "--json")
    code, uploaded = _run_json("page", "save", str(page), "--no-fonts", "--json")
    assert code == 0, uploaded
    assert uploaded["id"] == saved["id"]
    assert uploaded["sha256"] in mock_relay.store
    assert "relay_pending" not in uploaded

    pin = next(p for p in load_pins() if p["id"] == saved["id"])
    assert not pin.get("relay_pending")
    assert not pin.get("local_only")
    assert pin["relay_url"] == mock_relay.url


def test_background_refresh_keeps_pending_page_local_until_relay_is_set(
    home: Path, tmp_path: Path, mock_relay: _MockRelay
) -> None:
    from syke.cli_commands.page import refresh_modified_saved_pages

    page = _write_page(tmp_path)

    def _set_mtime(seconds_ago: int) -> None:
        stamp = time.time_ns() - seconds_ago * 1_000_000_000
        os.utime(page, ns=(stamp, stamp))

    def _edit(body: str, seconds_ago: int) -> None:
        page.write_text(f"<html><head><title>Plan</title></head><body>{body}</body></html>")
        _set_mtime(seconds_ago)

    _set_mtime(300)
    _, saved = _run_json("page", "save", str(page), "--no-fonts", "--json")
    page_id = saved["id"]

    _edit("Second", 200)
    assert refresh_modified_saved_pages(home=home, debounce_s=0) == 1
    pin = next(p for p in load_pins() if p["id"] == page_id)
    assert pin["relay_pending"] is True
    assert "Second" in Path(pin["local_html_path"]).read_text()
    assert mock_relay.store == {}

    save_network_config(NetworkConfig(relay_url=mock_relay.url))
    _edit("Third", 100)
    assert refresh_modified_saved_pages(home=home, debounce_s=0) == 1
    pin = next(p for p in load_pins() if p["id"] == page_id)
    assert not pin.get("relay_pending")
    assert pin["relay_url"] == mock_relay.url
    assert pin["sha256"] in mock_relay.store


def test_page_save_falls_back_local_only_when_default_relay_rejects_key(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from syke.net import blossom

    def _reject(self, identity, ciphertext, *, ttl_seconds=0):
        raise blossom.BlossomError("Blob upload rejected (403): restricted: pubkey not allowlisted")

    monkeypatch.setattr(blossom.BlossomClient, "upload_blob", _reject)
    save_network_config(NetworkConfig(relay_url=DEFAULT_RELAY_URL))

    code, saved = _run_json("page", "save", str(_write_page(tmp_path)), "--no-fonts", "--json")
    assert code == 0
    assert saved["relay_pending"] is True
    assert DEFAULT_RELAY_URL in saved["note"]
    assert "syke setup relay id" in saved["note"]


def test_page_save_on_own_relay_that_rejects_key_fails_loudly(
    home: Path, tmp_path: Path, mock_relay: _MockRelay
) -> None:
    mock_relay.allowed = {"f" * 64}
    _run_json("setup", "relay", "use", mock_relay.url, "--no-check", "--json")

    code, out = _run("page", "save", str(_write_page(tmp_path)), "--no-fonts", "--json")
    assert code == 1
    err = json.loads(out)
    assert err["ok"] is False
    assert "403" in err["error"]
    assert "syke setup relay id" in err["hint"]
    assert "SYKE_OWNER_PUBKEYS" in err["hint"]
    assert not [p for p in load_pins() if p.get("relay_pending")]


def test_pair_without_relay_fails_fast_and_writes_nothing(home: Path) -> None:
    code, out = _run("peers", "pair")
    assert code == 1
    assert "no relay is set up" in out
    assert "syke setup relay id" in out
    assert "docker compose up -d" in out
    assert "syke setup relay use" in out
    assert not (_net_dir(home) / "devices.json").exists()
    assert is_relay_configured() is False, "a failed pair must not mark the machine configured"


def test_pair_fails_fast_when_relay_rejects_owner_key(home: Path, mock_relay: _MockRelay) -> None:
    load_or_create_owner_identity()
    mock_relay.allowed = {"f" * 64}
    _run_json("setup", "relay", "use", mock_relay.url, "--no-check", "--json")

    code, out = _run("peers", "pair")
    assert code == 1
    assert "does not accept your owner key" in out
    assert "syke setup relay id" in out


def test_discovery_surfaces_relay_commands_and_state(home: Path) -> None:
    relay_cmds = [m["command"] for m in search_capabilities("relay", home=home)["matches"]]
    assert relay_cmds[:3] == [
        "syke setup relay id --json",
        "syke setup relay use <url> --json",
        "syke setup relay check --json",
    ], relay_cmds
    selfhost = search_capabilities("self-host my own relay", home=home)["matches"]
    assert selfhost[0]["command"] == "syke setup relay id --json"
    pair_cmds = [m["command"] for m in search_capabilities("pair", home=home)["matches"]]
    assert "syke peers pair" in pair_cmds[0], pair_cmds

    data = build_orientation_payload("alice", home=home, write_cache=False)["data"]
    assert data["network"]["relay_configured"] is False
    assert data["lifecycle"]["relay_check_command"] == "syke setup relay check --json"

    _net_dir(home).mkdir(parents=True, exist_ok=True)
    (_net_dir(home) / "devices.json").write_text("{}")
    data = build_orientation_payload("alice", home=home, write_cache=False)["data"]
    assert data["network"]["relay_configured"] is True

    code, out = _run("setup", "relay", "--help")
    assert code == 0
    for sub in ("id", "use", "check"):
        assert f"\n  {sub}" in out


def test_remove_pin_ignores_empty_or_blank_id(home: Path, tmp_path: Path) -> None:
    from syke.pages.store import remove_pin, upsert_pin

    page = _write_page(tmp_path)
    upsert_pin(
        {
            "id": "pg_keep_me",
            "title": "Keep Me",
            "source_path": str(page),
            "sha256": "a" * 64,
        },
        home=home,
    )
    assert remove_pin("", home=home) is None
    assert remove_pin("   ", home=home) is None
    assert [p["id"] for p in load_pins(home=home)] == ["pg_keep_me"]
