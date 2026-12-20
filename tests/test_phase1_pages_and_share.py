"""Phase 1 tests: Safe File Reader, HTML bundler, syke-blob-v1 crypto, page pin, and share gates."""

from __future__ import annotations

import hashlib
import http.server
import json
import threading
from pathlib import Path

import pytest
from click.testing import CliRunner
from cryptography.exceptions import InvalidTag

from syke.entrypoint import cli
from syke.net.crypto import b64url_decode, decrypt_html_blob, encrypt_html_blob
from syke.pages.bundle import bundle_html_file
from syke.pages.safe_reader import (
    SafeReadError,
    SecretLeakError,
    safe_read_under_root,
    scan_text_for_secrets,
    validate_external_url_no_ssrf,
)


def test_safe_reader_blocks_symlinks_traversal_and_secrets(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    ok_file = root / "hello.txt"
    ok_file.write_text("safe", encoding="utf-8")
    assert safe_read_under_root(root, Path("hello.txt")) == b"safe"

    outside = tmp_path / "secret.txt"
    outside.write_text("top-secret", encoding="utf-8")

    # 1. Directory traversal blocked
    with pytest.raises(SafeReadError):
        safe_read_under_root(root, Path("../secret.txt"))

    # 2. Symlink escape blocked
    sym = root / "link.txt"
    sym.symlink_to(outside)
    with pytest.raises(SafeReadError):
        safe_read_under_root(root, Path("link.txt"))

    # 3. Denied sensitive filenames & directories blocked
    env_file = root / ".env"
    env_file.write_text("TOKEN=123", encoding="utf-8")
    with pytest.raises(SafeReadError):
        safe_read_under_root(root, Path(".env"))

    db_file = root / "syke.db"
    db_file.write_bytes(b"sqlite")
    with pytest.raises(SafeReadError):
        safe_read_under_root(root, Path("syke.db"))


def test_ssrf_guard_blocks_localhost_and_private_ips() -> None:
    for bad in (
        "http://example.com/a.css",
        "https://127.0.0.1:8765/api/current-graph",
        "https://localhost/secret",
        "https://169.254.169.254/latest/meta-data/",
        "https://192.168.1.71/admin",
    ):
        with pytest.raises(SafeReadError):
            validate_external_url_no_ssrf(bad)


def test_post_bundle_secret_scanner_blocks_laundered_credentials(tmp_path: Path) -> None:
    # Even if an agent copies a secret into a harmless-looking .html file, bundler refuses it!
    html = tmp_path / "summary.html"
    fake_aws = "AKIA" + "IOSFODNN7EXAMPLE"
    html.write_text(f"<html><body><p>Key: {fake_aws}</p></body></html>", encoding="utf-8")

    assert "AWS access key" in scan_text_for_secrets(html.read_text(encoding="utf-8"))
    with pytest.raises(SecretLeakError):
        bundle_html_file(html, inline_external_fonts=False)


def test_bundle_inlines_local_assets_and_injects_localstorage_shim(tmp_path: Path) -> None:
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "dot.svg").write_text("<svg></svg>", encoding="utf-8")
    (tmp_path / "style.css").write_text("body { color: #111; }", encoding="utf-8")
    (tmp_path / "app.js").write_text("localStorage.setItem('k', 'v');", encoding="utf-8")
    index = tmp_path / "index.html"
    index.write_text(
        "<!doctype html><html><head><title>Demo Page</title>"
        '<link rel="stylesheet" href="./style.css"></head>'
        '<body><img src="./assets/dot.svg"><script src="./app.js"></script></body></html>',
        encoding="utf-8",
    )

    res = bundle_html_file(index, inline_external_fonts=False)
    assert res.title == "Demo Page"
    assert res.inlined_local_assets == 3
    assert "data:image/svg+xml;base64," in res.html
    assert "body { color: #111; }" in res.html
    assert "localStorage.setItem('k', 'v');" in res.html
    assert 'data-syke-shim="1"' in res.html
    # Source file untouched
    assert 'href="./style.css"' in index.read_text(encoding="utf-8")


def test_syke_blob_v1_encrypt_decrypt_roundtrip_and_tamper_detection() -> None:
    enc = encrypt_html_blob(
        "<h1>Hello Syke</h1>",
        title="Greeting",
        source_ref="desktop-b://hello.html",
    )
    html, meta = decrypt_html_blob(enc.ciphertext, key=enc.key, expected_sha256=enc.sha256)
    assert html == "<h1>Hello Syke</h1>"
    assert meta["title"] == "Greeting"
    assert meta["source_ref"] == "desktop-b://hello.html"

    # Tampered byte fails SHA-256 and AES-GCM authentication
    bad = bytearray(enc.ciphertext)
    bad[-1] ^= 0xFF
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        decrypt_html_blob(bytes(bad), key=enc.key, expected_sha256=enc.sha256)
    with pytest.raises(InvalidTag):
        decrypt_html_blob(bytes(bad), key=enc.key)


def _start_mock_blossom() -> tuple[http.server.ThreadingHTTPServer, dict[str, bytes], str]:
    store: dict[str, bytes] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def do_PUT(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            auth = self.headers.get("Authorization", "")
            if not auth.startswith("Nostr "):
                self.send_response(403)
                self.end_headers()
                return
            if self.path == "/upload":
                sha = hashlib.sha256(body).hexdigest()
                store[sha] = body
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"sha256": sha, "size": len(body)}).encode())
                return
            self.send_response(404)
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            sha = self.path.removeprefix("/blob/").lstrip("/")
            if sha in store:
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.end_headers()
                self.wfile.write(store[sha])
                return
            self.send_response(404)
            self.end_headers()

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, store, f"http://127.0.0.1:{port}"


def test_cli_page_pin_hides_key_and_share_gates_public_in_agent_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    srv, store, relay_url = _start_mock_blossom()
    try:
        page_file = tmp_path / "plan.html"
        page_file.write_text(
            "<html><head><title>My Plan</title></head><body>Hi</body></html>", encoding="utf-8"
        )

        monkeypatch.setenv("SYKE_RELAY_URL", relay_url)
        monkeypatch.setenv("SYKE_VIEWER_URL", "https://view.mysyke.com")

        runner = CliRunner()

        # 1. `syke page save --json` succeeds and NEVER leaks #k= or key_b64url to stdout
        res_pin = runner.invoke(cli, ["page", "save", str(page_file), "--no-fonts", "--json"])
        assert res_pin.exit_code == 0, res_pin.output
        payload = json.loads(res_pin.output)
        assert payload["ok"] is True
        assert "key_b64url" not in res_pin.output
        assert "#k=" not in res_pin.output
        assert payload["sha256"] in store

        # 2. `syke share` creates private #b=...&r=...&k=... link that decrypts cleanly
        res_share = runner.invoke(cli, ["share", str(page_file), "--no-fonts", "--json"])
        assert res_share.exit_code == 0, res_share.output
        sp = json.loads(res_share.output)
        assert sp["ok"] is True
        assert "#b=" in sp["share_url"] and "&k=" in sp["share_url"]
        k_val = sp["share_url"].split("&k=")[1]
        html_out, meta_out = decrypt_html_blob(
            store[sp["sha256"]],
            key=b64url_decode(k_val),
            expected_sha256=sp["sha256"],
        )
        assert "Hi" in html_out
        assert meta_out["title"] == "My Plan"

        # 3. `syke share --public` inside agent env refuses direct publish & stages approval token
        monkeypatch.setenv("CLAUDECODE", "1")
        res_pub = runner.invoke(
            cli,
            ["share", str(page_file), "--public", "--slug", "demo-plan", "--no-fonts", "--json"],
        )
        assert res_pub.exit_code == 2
        pub_payload = json.loads(res_pub.output)
        assert pub_payload["status"] == "approval_required"
        assert "syke share --approve " in pub_payload["human_command"]

        # 4. Verify there is NO --yes or --force option registered on `syke share`
        share_cmd = cli.commands["share"]
        all_opts = {opt for p in share_cmd.params for opt in getattr(p, "opts", ())}
        assert "--yes" not in all_opts
        assert "-y" not in all_opts
        assert "--force" not in all_opts
    finally:
        srv.shutdown()
        srv.server_close()
