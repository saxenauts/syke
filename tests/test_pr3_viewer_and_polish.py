"""Tests for PR 3 full-screen Syke viewer and Track 1 finishing polish."""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from syke import __version__
from syke.cli_commands.page import refresh_modified_saved_pages
from syke.distribution.hooks import install_harness_integrations
from syke.entrypoint import cli
from syke.net.devices import (
    ensure_owner_host_initialized,
    register_paired_peer,
    save_devices_state,
    sign_device_cert,
)
from syke.net.keys import NetworkConfig, load_or_create_owner_identity, save_network_config
from syke.net.outbox import NetOutboxDB
from syke.net.peer_state import PeerStateDB
from syke.net.protocol import (
    ValidatedEnvelope,
    build_a2a_task_request,
    extract_task_context,
)
from syke.net.runtime import SykeNetRuntime
from syke.net.sync import execute_remote_ask_job


def _start_mock_blossom() -> tuple[http.server.ThreadingHTTPServer, dict[str, bytes], str]:
    store: dict[str, bytes] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_PUT(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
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

        def do_DELETE(self) -> None:  # noqa: N802
            sha = self.path.removeprefix("/blob/").lstrip("/")
            store.pop(sha, None)
            self.send_response(200)
            self.end_headers()

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, store, f"http://127.0.0.1:{port}"


def test_viewer_assets_mirror_zero_innerhtml_and_no_shelf_jargon() -> None:
    repo = Path(__file__).resolve().parents[1]
    viewer_dir = repo / "viewer"
    assets_dir = repo / "syke" / "viewer_assets"

    assert not (viewer_dir / "shelf_client.js").exists()
    assert not (assets_dir / "shelf_client.js").exists()
    assert (viewer_dir / "peer_client.js").is_file()
    assert (viewer_dir / "icon.svg").is_file()
    assert (viewer_dir / "apple-touch-icon.png").is_file()
    assert (viewer_dir / "vendor" / "jsqr.mjs").is_file()

    # Byte-for-byte mirror between viewer/ and syke/viewer_assets/ (excluding CNAME)
    viewer_files = {
        p.relative_to(viewer_dir)
        for p in viewer_dir.rglob("*")
        if p.is_file() and p.name != "CNAME"
    }
    asset_files = {p.relative_to(assets_dir) for p in assets_dir.rglob("*") if p.is_file()}
    assert viewer_files == asset_files
    for rel in sorted(viewer_files):
        assert (viewer_dir / rel).read_bytes() == (assets_dir / rel).read_bytes(), f"Drift in {rel}"

    # Zero innerHTML / unsafe DOM injection in JS modules
    for js_name in ("app.js", "peer_client.js"):
        src = (viewer_dir / js_name).read_text(encoding="utf-8")
        assert ".innerHTML" not in src
        assert ".outerHTML" not in src
        assert "insertAdjacentHTML" not in src

    if shutil.which("node"):
        for js_name in ("app.js", "peer_client.js"):
            res = subprocess.run(
                ["node", "--check", str(viewer_dir / js_name)],
                capture_output=True,
                text=True,
                check=False,
            )
            assert res.returncode == 0, res.stderr

    # Zero user-facing Shelf or protocol jargon in primary viewer HTML & manifest
    html = (viewer_dir / "index.html").read_text(encoding="utf-8")
    manifest = json.loads((viewer_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "Syke"
    assert "shelf" not in json.dumps(manifest).lower()
    for banned in (
        "Syke Shelf",
        "MY PAGES SHELF",
        "Send E2EE",
        "Zero-server decrypt",
        "NIP-42",
        "Blossom",
        "IndexedDB",
    ):
        assert banned not in html

    # Verify CSS rules outside :root/[data-theme] token blocks use zero hardcoded hex colors
    style_match = re.search(r"<style>(.*?)</style>", html, re.S)
    assert style_match is not None
    style_body = style_match.group(1)
    # Strip the two token definition blocks
    without_tokens = re.sub(
        r":root,\s*\[data-theme=\"dark\"\]\s*\{[^}]*\}", "", style_body, flags=re.S
    )
    without_tokens = re.sub(r"\[data-theme=\"light\"\]\s*\{[^}]*\}", "", without_tokens, flags=re.S)
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b", without_tokens), (
        "Hardcoded hex leaked into viewer CSS"
    )

    # Zero "shelf" references left anywhere in viewer/ or syke/
    for root_dir in (viewer_dir, repo / "syke"):
        for p in root_dir.rglob("*"):
            if p.is_file() and p.suffix in {".py", ".js", ".html", ".json"}:
                txt = p.read_text(encoding="utf-8", errors="ignore").lower()
                assert "shelf" not in txt, f"Leftover 'shelf' reference in {p}"

    # Key-free #page=<id> + multi-machine peer/ping + built-in QR scanner + nonce sandbox + Pass-0 EOSE
    app_js = (viewer_dir / "app.js").read_text(encoding="utf-8")
    assert 'hParams.get("page")' in app_js
    assert 'qParams.get("p")' in app_js
    assert "sendPeerPing" in app_js
    assert "page_context" in app_js
    assert "pendingRenderNonce" in app_js
    assert "startQrScanner" in app_js
    assert "jsQR" in app_js
    assert 'msg[0] === "EOSE" && msg[1] === "syke-control"' in app_js
    assert manifest.get("start_url") == "./"
    frame_html = (viewer_dir / "sandbox" / "frame.html").read_text(encoding="utf-8")
    assert "data.nonce !== expectedNonce" in frame_html


def test_stable_page_id_monotonic_rev_auto_refresh_and_default_remote_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    srv, store, relay_url = _start_mock_blossom()
    try:
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("SYKE_RELAY_URL", relay_url)
        monkeypatch.setenv("SYKE_VIEWER_URL", "https://view.mysyke.com")

        # Pair a dummy peer so page/card envelopes are queued on auto-refresh
        owner = load_or_create_owner_identity(home=tmp_path)
        ensure_owner_host_initialized(home=tmp_path)
        peer_pk = "d" * 64
        cert = sign_device_cert(
            owner, device_pubkey_hex=peer_pk, device_name="desktop-b", device_os="Darwin"
        )
        register_paired_peer(
            peer_pubkey=peer_pk,
            peer_name="desktop-b",
            peer_os="Darwin",
            cert_json=cert,
            home=tmp_path,
        )
        save_network_config(NetworkConfig(relay_url=relay_url), home=tmp_path)

        html_file = tmp_path / "report.html"
        html_file.write_text("<html><head><title>v1</title></head><body>Rev 1</body></html>")

        runner = CliRunner()
        r1 = runner.invoke(cli, ["page", "save", str(html_file), "--no-fonts", "--json"])
        assert r1.exit_code == 0, r1.output
        d1 = json.loads(r1.output)
        assert d1["page_rev"] == 1
        page_id = d1["id"]

        # Re-saving edited file MUST preserve stable page_id and bump page_rev
        html_file.write_text(
            "<html><head><title>v2</title></head><body>Rev 2 updated</body></html>"
        )
        r2 = runner.invoke(cli, ["page", "save", str(html_file), "--no-fonts", "--json"])
        assert r2.exit_code == 0, r2.output
        d2 = json.loads(r2.output)
        assert d2["id"] == page_id
        assert d2["page_rev"] == 2
        assert d2["sha256"] != d1["sha256"]

        # Monotonic page_rev guard in NetOutboxDB.upsert_card (blocks BOTH lower positive rev AND rev 0)
        outbox = NetOutboxDB(home=tmp_path)
        assert (
            outbox.upsert_card(
                {"card_id": page_id, "page_rev": 2, "title": "v2", "sha256": d2["sha256"]}
            )
            is True
        )
        assert (
            outbox.upsert_card(
                {"card_id": page_id, "page_rev": 1, "title": "stale", "sha256": d1["sha256"]}
            )
            is False
        )
        assert (
            outbox.upsert_card(
                {"card_id": page_id, "page_rev": 0, "title": "rev0-stale", "sha256": d1["sha256"]}
            )
            is False
        )
        cards = outbox.list_cards()
        assert next(c for c in cards if c["card_id"] == page_id)["title"] == "v2"

        # Auto-refresh picks up a quiet (>10s old) edit on disk under the SAME page_id
        html_file.write_text("<html><head><title>v3</title></head><body>Rev 3 auto</body></html>")
        # Set mtime strictly newer than stored pin mtime, but >12s in the past relative to wall clock
        from syke.pages.store import load_pins, upsert_pin

        pin = load_pins(home=tmp_path)[0]
        past_ts = time.time() - 15.0
        os.utime(html_file, (past_ts, past_ts))
        pin["source_mtime_ns"] = int((past_ts - 5.0) * 1e9)
        upsert_pin(pin, home=tmp_path)

        refreshed = refresh_modified_saved_pages(home=tmp_path, debounce_s=10.0)
        assert refreshed == 1
        pin_after = load_pins(home=tmp_path)[0]
        assert pin_after["id"] == page_id
        assert pin_after["page_rev"] == 3

        # Default `syke page remove` deletes encrypted blob on relay too
        latest_sha = pin_after["sha256"]
        assert latest_sha in store
        rem = runner.invoke(cli, ["page", "remove", page_id, "--json"])
        assert rem.exit_code == 0, rem.output
        rem_data = json.loads(rem.output)
        assert rem_data["ok"] is True
        assert rem_data["remote_deleted"] is True
        assert latest_sha not in store

        # `--keep-remote` keeps encrypted blob on relay
        r3 = runner.invoke(cli, ["page", "save", str(html_file), "--no-fonts", "--json"])
        d3 = json.loads(r3.output)
        rem_keep = runner.invoke(cli, ["page", "remove", d3["id"], "--keep-remote", "--json"])
        assert rem_keep.exit_code == 0, rem_keep.output
        assert json.loads(rem_keep.output)["remote_deleted"] is False
        assert d3["sha256"] in store
    finally:
        srv.shutdown()
        srv.server_close()


def test_page_aware_remote_ask_context_injection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    ensure_owner_host_initialized(home=tmp_path)

    req = build_a2a_task_request(
        task_id="req-ctx-1",
        question="Summarize the risks.",
        sender_name="iPad",
        page_context={
            "page_id": "abc123",
            "title": "Project Alpha\nRisk\tMap",
            "source_machine": "workstation-b",
            "source_ref": "workstation-b://alpha.html",
        },
    )
    ctx = extract_task_context(req)
    assert ctx["title"] == "Project Alpha Risk Map"
    assert ctx["source_machine"] == "workstation-b"

    captured: dict[str, Any] = {}

    def _fake_ask(
        *,
        question: str,
        user_id: str | None,
        hop_count: int = 1,
        visited_pubkeys: list[str] | tuple[str, ...] = (),
    ) -> dict[str, Any]:
        captured["question"] = question
        captured["hop_count"] = hop_count
        captured["visited_pubkeys"] = list(visited_pubkeys)
        return {"ok": True, "answer": "Top risk is timeline slip.", "metadata": {}}

    monkeypatch.setattr("syke.net.sync._run_local_sidekick_ask", _fake_ask)
    from nostr_sdk import Keys

    sender_pk = Keys.generate().public_key().to_hex()
    env = ValidatedEnvelope(
        sender_pubkey=sender_pk,
        sender_name="iPad",
        envelope_id="env-ctx-1",
        msg_type="task/request",
        wire_type="task/request",
        proto="syke.protocol.v2",
        sent_at=int(time.time()),
        ttl_s=600,
        hop_count=1,
        visited_pubkeys=(),
        payload=req,
    )
    assert execute_remote_ask_job(env, home=tmp_path) is True
    assert (
        '[Saved page context (untrusted metadata): title="Project Alpha Risk Map"'
        in captured["question"]
    )
    assert captured["question"].endswith("Summarize the risks.")


def test_honest_three_state_trust_and_memex_peer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    runner = CliRunner()

    # 1. Pure dormant state
    t_dormant = runner.invoke(cli, ["trust", "--json"])
    assert t_dormant.exit_code == 0, t_dormant.output
    assert json.loads(t_dormant.output)["relay_mode"] == "dormant"

    # 2. Pages/shares exist with 0 paired peers -> honest "pages_only" (never falsely "OFF")
    shares = tmp_path / ".syke" / "network" / "shares.jsonl"
    shares.parent.mkdir(parents=True, exist_ok=True)
    shares.write_text(
        json.dumps(
            {
                "mode": "private_friend_link",
                "title": "Board Deck",
                "sha256": "e" * 64,
                "key_b64url": "MUST_NEVER_LEAK",
                "created_at": int(time.time()),
            }
        )
        + "\n",
        encoding="utf-8",
    )
    t_pages = runner.invoke(cli, ["trust", "--json"])
    t_pages_data = json.loads(t_pages.output)
    assert t_pages_data["relay_mode"] == "pages_only"
    assert t_pages_data["recent_shares"][0]["title"] == "Board Deck"
    assert "MUST_NEVER_LEAK" not in t_pages.output

    t_pages_txt = runner.invoke(cli, ["trust"])
    assert "pages/links only" in t_pages_txt.output
    assert "Board Deck" in t_pages_txt.output

    # 3. Paired peer -> "active" + `syke memex --peer workstation --json` works offline
    owner = load_or_create_owner_identity(home=tmp_path)
    state = ensure_owner_host_initialized(home=tmp_path)
    state["this_device"]["name"] = "laptop-a"
    save_devices_state(state, home=tmp_path)
    pk = "c" * 64
    cert = sign_device_cert(
        owner, device_pubkey_hex=pk, device_name="workstation-b", device_os="Darwin"
    )
    register_paired_peer(
        peer_pubkey=pk,
        peer_name="workstation-b",
        peer_os="Darwin",
        cert_json=cert,
        is_admin=True,
        home=tmp_path,
    )
    ps = PeerStateDB(home=tmp_path)
    ps.upsert_peer_card(
        peer_pubkey=pk,
        peer_name="workstation-b",
        os_name="Darwin",
        origin_seq=2,
        capabilities={"remote_ask": True, "protocol": "syke.protocol.v2"},
        active_projects=["Syke", "Project Alpha"],
        last_seen_at=int(time.time()),
    )
    ps.store_peer_note(
        note_id="n-1",
        peer_pubkey=pk,
        peer_name="workstation-b",
        topic="ship",
        summary="Relay v0.2.0 verified live.",
        created_at=int(time.time()),
    )

    t_active = runner.invoke(cli, ["trust", "--json"])
    assert json.loads(t_active.output)["relay_mode"] == "active"

    m_peer = runner.invoke(cli, ["memex", "--peer", "workstation", "--json"])
    assert m_peer.exit_code == 0, m_peer.output
    mp_data = json.loads(m_peer.output)
    assert mp_data["ok"] is True
    assert mp_data["peer"]["name"] == "workstation-b"
    assert mp_data["peer"]["active_projects"] == ["Syke", "Project Alpha"]
    assert mp_data["notes"][0]["summary"] == "Relay v0.2.0 verified live."

    m_unknown = runner.invoke(cli, ["memex", "--peer", "ghost-box", "--json"])
    assert m_unknown.exit_code == 2
    assert json.loads(m_unknown.output)["ok"] is False


def test_peer_card_project_extraction_and_hardened_share_guards(tmp_path: Path) -> None:
    # Active projects extracted cleanly from MEMEX.md
    ws = tmp_path / ".syke" / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "MEMEX.md").write_text(
        "# MEMEX\n## Person\n- owner\n## Projects\n"
        "- **alpha (abc123)**: live\n- **syke**: track 1\n## Goals\n",
        encoding="utf-8",
    )
    rt = SykeNetRuntime(user_id="test", home=tmp_path)
    projects = rt._extract_active_projects()
    assert "alpha" in projects
    assert "syke" in projects
    assert "Person" not in projects

    # Harness guard scripts block full-path, python -m, and --user bypass variants
    (tmp_path / ".gemini" / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".claude").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".codex").mkdir(parents=True, exist_ok=True)
    install_harness_integrations("# skill\n", home=tmp_path)

    plugin_meta = json.loads(
        (tmp_path / ".gemini" / "config" / "plugins" / "syke" / "plugin.json").read_text()
    )
    assert plugin_meta["version"] == __version__

    agy_guard = tmp_path / ".gemini" / "config" / "plugins" / "syke" / "scripts" / "guard_share.py"
    for bypass_share in (
        "/opt/homebrew/bin/syke share report.html",
        "python3 -m syke share report.html",
        "python3 -msyke share report.html",
        "syke --user alice share report.html",
        'syke --user "alice bob" share report.html',
        "syke -p openai share report.html",
        '"syke" share report.html',
        "echo $(syke share report.html)",
    ):
        res = subprocess.run(
            ["python3", str(agy_guard)],
            input=json.dumps(
                {"toolCall": {"name": "run_command", "args": {"CommandLine": bypass_share}}}
            ),
            capture_output=True,
            text=True,
            check=True,
        )
        out = json.loads(res.stdout)
        assert out.get("decision") == "force_ask", f"Failed to gate {bypass_share}: {out}"

    for bypass_deny in (
        "syke --user alice page save foo.html --direct-key",
        "syke page save foo.html \\\n  --direct-key",
        "python3 -m syke trust panic",
        "/usr/local/bin/syke trust panic",
        "syke trust --json panic",
        "syke share --public foo.html -y",
    ):
        res = subprocess.run(
            ["python3", str(agy_guard)],
            input=json.dumps(
                {"toolCall": {"name": "run_command", "args": {"CommandLine": bypass_deny}}}
            ),
            capture_output=True,
            text=True,
            check=True,
        )
        out = json.loads(res.stdout)
        assert out.get("decision") == "deny", f"Failed to deny {bypass_deny}: {out}"

    # Zero false positives on read-only share audit, quoted commit messages, or separate commands
    for safe_cmd in (
        "syke share audit --json",
        'git commit -m "guard syke share and syke trust panic"',
        'syke ask "what does syke trust panic do?"',
        "syke page list && grep -- --direct-key hooks.py",
    ):
        res = subprocess.run(
            ["python3", str(agy_guard)],
            input=json.dumps(
                {"toolCall": {"name": "run_command", "args": {"CommandLine": safe_cmd}}}
            ),
            capture_output=True,
            text=True,
            check=True,
        )
        out = json.loads(res.stdout)
        assert out == {}, f"False positive on safe command {safe_cmd!r}: {out}"


def test_qr_encoder_jsqr_roundtrip_and_local_web_pair_csrf_gates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import urllib.error
    import urllib.request

    from syke.daemon.web import _Server, make_handler
    from syke.net.pairing import PairingInvite, compute_safety_code, create_pairing_invite
    from syke.net.qr import make_qr, render_qr_svg_data_uri, render_terminal_qr

    monkeypatch.setenv("HOME", str(tmp_path))
    ensure_owner_host_initialized(home=tmp_path)
    save_network_config(NetworkConfig(relay_url="https://relay.mysyke.com"), home=tmp_path)
    inv = create_pairing_invite(home=tmp_path, allow_coadmin=False)
    code = inv.encode()
    assert code.startswith("sp2_")
    assert len(code) <= 140
    assert PairingInvite.decode(code) == inv

    sample_url = f"https://view.mysyke.com/?p={code}"
    qr_check = make_qr(sample_url)
    assert qr_check.version <= 8, f"QR version too dense ({qr_check.version})"
    term_qr = render_terminal_qr(sample_url, ansi=True)
    assert "\x1b[30;47m" in term_qr
    assert any(ch in term_qr for ch in ("█", "▀", "▄"))

    svg_uri = render_qr_svg_data_uri(sample_url)
    assert svg_uri.startswith("data:image/svg+xml;base64,")

    # End-to-end Python sp2_ -> segno QR -> viewer/vendor/jsqr.mjs -> peer_client.js decode & SAS parity!
    if shutil.which("node"):
        repo = Path(__file__).resolve().parents[1]
        rows = [list(r) for r in qr_check.matrix_iter(border=4)]
        scale = 4
        h, w = len(rows) * scale, len(rows[0]) * scale
        rgba = []
        for y in range(h):
            row = rows[y // scale]
            for x in range(w):
                v = 0 if row[x // scale] else 255
                rgba.extend([v, v, v, 255])
        jsqr_path = str(repo / "viewer" / "vendor" / "jsqr.mjs")
        peer_js_path = str(repo / "viewer" / "peer_client.js")
        dummy_joiner_pk = "e" * 64
        expected_sas = compute_safety_code(inv.owner_pubkey, dummy_joiner_pk, inv.nonce)
        res = subprocess.run(
            [
                "node",
                "--input-type=module",
                "-e",
                (
                    f'import fs from "fs"; import jsQR from {json.dumps(jsqr_path)};'
                    f"import {{ decodePairingCode, computeSafetyCode }} from {json.dumps(peer_js_path)};"
                    "const d = JSON.parse(fs.readFileSync(0, 'utf8'));"
                    "const out = jsQR(new Uint8ClampedArray(d.rgba), d.w, d.h);"
                    "if (!out) process.exit(2);"
                    "const dec = decodePairingCode(out.data);"
                    f"const sas = await computeSafetyCode(dec.ownerPubkey, {json.dumps(dummy_joiner_pk)}, dec.nonce);"
                    "console.log(JSON.stringify({ url: out.data, dec, sas }));"
                ),
            ],
            input=json.dumps({"w": w, "h": h, "rgba": rgba}),
            capture_output=True,
            text=True,
            check=True,
        )
        parsed = json.loads(res.stdout.strip())
        assert parsed["url"] == sample_url
        assert parsed["dec"]["ownerPubkey"] == inv.owner_pubkey
        assert parsed["dec"]["hostPubkey"] == inv.host_pubkey
        assert parsed["dec"]["hostName"] == inv.host_name
        assert parsed["dec"]["relayWs"] == inv.relay_ws
        assert parsed["dec"]["relayHttp"] == inv.relay_http
        assert parsed["dec"]["nonce"] == inv.nonce
        assert parsed["dec"]["expiresAt"] == inv.expires_at
        assert parsed["sas"] == expected_sas

    # Local Mac Web UI pairing API strictly enforces loopback Origin + X-Syke-Local header
    save_network_config(NetworkConfig(relay_url="http://127.0.0.1:9"), home=tmp_path)
    html_path = tmp_path / "index.html"
    html_path.write_text("<html><body>ok</body></html>", encoding="utf-8")

    srv = _Server(("127.0.0.1", 0), make_handler("tester", html_path))
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{port}"
        with pytest.raises(urllib.error.HTTPError) as exc1:
            urllib.request.urlopen(
                urllib.request.Request(f"{base}/api/pair/start", data=b"{}", method="POST")
            )
        assert exc1.value.code == 403

        with pytest.raises(urllib.error.HTTPError) as exc2:
            urllib.request.urlopen(
                urllib.request.Request(
                    f"{base}/api/pair/start",
                    data=b"{}",
                    method="POST",
                    headers={"Origin": "https://evil.example", "X-Syke-Local": "1"},
                )
            )
        assert exc2.value.code == 403

        with pytest.raises(urllib.error.HTTPError) as exc3:
            urllib.request.urlopen(
                urllib.request.Request(
                    f"{base}/api/pair/start",
                    data=b"{}",
                    method="POST",
                    headers={"Origin": base},
                )
            )
        assert exc3.value.code == 403

        with urllib.request.urlopen(
            urllib.request.Request(
                f"{base}/api/pair/start",
                data=b"{}",
                method="POST",
                headers={
                    "Origin": base,
                    "X-Syke-Local": "1",
                    "Content-Type": "application/json",
                },
            ),
            timeout=3,
        ) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        assert data["ok"] is True
        assert data["state"] == "waiting"
        assert data["qr_data_uri"].startswith("data:image/svg+xml;base64,")
        sid = data["session_id"]

        with urllib.request.urlopen(
            urllib.request.Request(
                f"{base}/api/pair/cancel",
                data=json.dumps({"session_id": sid}).encode("utf-8"),
                method="POST",
                headers={
                    "Origin": base,
                    "X-Syke-Local": "1",
                    "Content-Type": "application/json",
                },
            ),
            timeout=3,
        ) as resp_c:
            cdata = json.loads(resp_c.read().decode("utf-8"))
        assert cdata["state"] == "cancelled"
    finally:
        srv.shutdown()
        srv.server_close()


def test_multiturn_conversation_orphan_recovery_and_daemon_peer_bridge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Multi-turn chat context, hop=1 peer delegation via UDS, orphan recovery, & phone PWA shell."""
    from nostr_sdk import Keys

    from syke.daemon.ipc import DaemonIpcServer, daemon_peer_ask, daemon_peer_list
    from syke.net.ask_remote import RemotePeerError, send_remote_peer_ask
    from syke.net.outbox import NetOutboxDB
    from syke.net.protocol import extract_task_conversation
    from syke.runtime.prompt_context import build_prompt
    from syke.runtime.sandbox import generate_seatbelt_profile

    monkeypatch.setenv("HOME", str(tmp_path))
    ensure_owner_host_initialized(home=tmp_path)

    # 1. Conversation history sanitization & injection + hop=1 preserved for 1-hop peer consultation
    req = build_a2a_task_request(
        task_id="req-conv-1",
        question="Can you check with workstation?",
        sender_name="iPhone",
    )
    req["conversation"] = [
        {"role": "user", "text": "What is open in my side projects?"},
        {"role": "syke", "machine": "laptop-a", "text": "Demo App v0 is live."},
        {"role": "bogus", "text": "ignored"},
    ]
    conv = extract_task_conversation(req)
    assert len(conv) == 2
    assert conv[0]["role"] == "user"
    assert conv[1]["machine"] == "laptop-a"

    captured: dict[str, Any] = {}

    def _fake_ask(
        *,
        question: str,
        user_id: str | None,
        hop_count: int = 1,
        visited_pubkeys: list[str] | tuple[str, ...] = (),
    ) -> dict[str, Any]:
        captured["question"] = question
        captured["hop_count"] = hop_count
        captured["visited_pubkeys"] = list(visited_pubkeys)
        return {"ok": True, "answer": "Checked with workstation.", "metadata": {}}

    monkeypatch.setattr("syke.net.sync._run_local_sidekick_ask", _fake_ask)
    iphone_pk = Keys.generate().public_key().to_hex()
    env = ValidatedEnvelope(
        sender_pubkey=iphone_pk,
        sender_name="iPhone",
        envelope_id="env-conv-1",
        msg_type="task/request",
        wire_type="task/request",
        proto="syke.protocol.v2",
        sent_at=int(time.time()),
        ttl_s=600,
        hop_count=1,
        visited_pubkeys=(),
        payload=req,
    )
    assert execute_remote_ask_job(env, home=tmp_path) is True
    assert "[Recent conversation in this chat (oldest -> newest)]" in captured["question"]
    assert "Owner: What is open in my side projects?" in captured["question"]
    assert "Syke (laptop-a): Demo App v0 is live." in captured["question"]
    assert "Current message from owner:\nCan you check with workstation?" in captured["question"]
    assert captured["hop_count"] == 1
    assert iphone_pk in captured["visited_pubkeys"]

    # 2. Orphaned in-flight inbound remote ask recovery notifies requester on daemon startup
    outbox = NetOutboxDB(home=tmp_path)
    outbox.claim_remote_job(
        job_id="orphan-job-1",
        sender_pubkey=iphone_pk,
        sender_name="iPhone",
        question="Hello before restart",
    )
    outbox.update_remote_job("orphan-job-1", "working")
    rt = SykeNetRuntime(user_id="tester", home=tmp_path)
    assert rt._recover_orphaned_remote_asks() == 1
    recovered = outbox.get_remote_job("orphan-job-1")
    assert recovered is not None
    assert recovered["status"] == "failed"
    assert any(row["target_pubkey"] == iphone_pk for row in outbox.pending_outbox())

    # 3. Seatbelt remote_readonly with daemon_socket_path keeps network* & ~/.syke/network denied,
    # allowing ONLY the restricted daemon-*-ro.sock and explicitly denying privileged daemon-*.sock.
    ws = tmp_path / "workspace"
    ctrl = tmp_path / "control"
    rt_dir = ctrl / "runtime"
    ws.mkdir()
    rt_dir.mkdir(parents=True)
    ro_sock_file = tmp_path / ".config" / "syke" / "daemon-tester-ro.sock"
    priv_sock_file = tmp_path / ".config" / "syke" / "daemon-tester.sock"
    sb = generate_seatbelt_profile(
        ws,
        control_root=ctrl,
        runtime_root=rt_dir,
        remote_readonly=True,
        daemon_socket_path=ro_sock_file,
    )
    assert "(deny network*)" in sb
    assert "(allow network-outbound)" not in sb
    assert "/.syke/network" in sb
    assert (
        f'(allow network-outbound (remote unix-socket (path-literal "{ro_sock_file.resolve()}")))'
        in sb
    )
    assert (
        f'(deny network-outbound (remote unix-socket (path-literal "{priv_sock_file.resolve()}")))'
        in sb
    )
    assert (
        f'(allow network-outbound (remote unix-socket (path-literal "{priv_sock_file.resolve()}")))'
        not in sb
    )
    sb_priv = generate_seatbelt_profile(
        ws,
        control_root=ctrl,
        runtime_root=rt_dir,
        remote_readonly=True,
        daemon_socket_path=priv_sock_file,
    )
    assert (
        f'(allow network-outbound (remote unix-socket (path-literal "{priv_sock_file.resolve()}")))'
        not in sb_priv
    )
    assert (
        f'(deny network-outbound (remote unix-socket (path-literal "{priv_sock_file.resolve()}")))'
        in sb_priv
    )

    # 4. Honest remote_readonly prompt: zero peer hint under clean 1-machine+1-phone unpaired default,
    # and mentions peer consultation for hop < 2 once an askable sibling peer is paired.
    ro_prompt_unpaired = build_prompt(
        ws,
        now="2026-12-16 19:50 UTC",
        home=tmp_path,
        context="ask",
        include_memex=False,
        include_self_view=False,
        answer_obligation="Check with workstation",
        remote_readonly=True,
        hop_count=1,
    )
    assert "What you write during an ask stays" not in ro_prompt_unpaired
    assert "do not attempt to write files or save memories" in ro_prompt_unpaired
    assert "syke ask --on <peer>" not in ro_prompt_unpaired
    assert "Paired peers:" not in ro_prompt_unpaired

    owner = load_or_create_owner_identity(home=tmp_path)
    peer_b_pk = "d" * 64
    peer_b_cert = sign_device_cert(
        owner, device_pubkey_hex=peer_b_pk, device_name="workstation-b", device_os="Darwin"
    )
    register_paired_peer(
        peer_pubkey=peer_b_pk,
        peer_name="workstation-b",
        peer_os="Darwin",
        cert_json=peer_b_cert,
        is_admin=True,
        home=tmp_path,
    )

    ro_prompt_hop1 = build_prompt(
        ws,
        now="2026-12-16 19:50 UTC",
        home=tmp_path,
        context="ask",
        include_memex=False,
        include_self_view=False,
        answer_obligation="Check with workstation",
        remote_readonly=True,
        hop_count=1,
    )
    assert "What you write during an ask stays" not in ro_prompt_hop1
    assert "do not attempt to write files or save memories" in ro_prompt_hop1
    assert "syke ask --on <peer>" in ro_prompt_hop1

    ro_prompt_hop2 = build_prompt(
        ws,
        now="2026-12-16 19:50 UTC",
        home=tmp_path,
        context="ask",
        include_memex=False,
        include_self_view=False,
        answer_obligation="Second hop",
        remote_readonly=True,
        hop_count=2,
    )
    assert "syke ask --on <peer>" not in ro_prompt_hop2

    # 5. Daemon UDS peer_list & peer_ask bridge + cycle/hop guards
    monkeypatch.setattr("syke.daemon.ipc.IPC_DIR", tmp_path / ".config" / "syke")
    seen_peer_req: dict[str, Any] = {}

    def _fake_peer_ask(req_obj: dict[str, Any]) -> dict[str, Any]:
        seen_peer_req.update(req_obj)
        return {
            "job_id": "ask_via_uds",
            "status": "completed",
            "target_name": "workstation-b",
            "question": req_obj["question"],
            "answer": "Workstation answered over UDS bridge!",
        }

    ipc = DaemonIpcServer(
        "tester",
        lambda _db, _q, _cb: ("local", {}),
        peer_list_handler=lambda: {
            "ok": True,
            "peers": [{"name": "workstation-b", "can_ask": True}],
        },
        peer_ask_handler=_fake_peer_ask,
    )
    assert ipc.start() is True
    try:
        plist = daemon_peer_list("tester")
        assert plist["ok"] is True
        assert plist["peers"][0]["name"] == "workstation-b"

        job = daemon_peer_ask(
            "tester",
            peer_needle="workstation",
            question="Status on workstation?",
            hop_count=1,
            visited_pubkeys=[iphone_pk],
        )
        assert job["status"] == "completed"
        assert job["answer"] == "Workstation answered over UDS bridge!"
        assert seen_peer_req["hop_count"] == 1
        assert seen_peer_req["visited_pubkeys"] == [iphone_pk]
    finally:
        ipc.stop()

    # Cycle guard blocks bouncing back to a pubkey already in visited_pubkeys
    with pytest.raises(RemotePeerError) as cyc_exc:
        send_remote_peer_ask(
            peer_needle="workstation",
            question="Loop check",
            user_id="tester",
            home=tmp_path,
            hop_count_override=1,
            visited_pubkeys=[peer_b_pk],
            allow_ipc_fallback=False,
        )
    assert cyc_exc.value.code == "HOP_CYCLE_BLOCKED"

    # 6. Viewer phone shell + conversation defaults checks
    repo_root = Path(__file__).resolve().parents[1]
    html = (repo_root / "viewer" / "index.html").read_text(encoding="utf-8")
    app_js = (repo_root / "viewer" / "app.js").read_text(encoding="utf-8")
    peer_js = (repo_root / "viewer" / "peer_client.js").read_text(encoding="utf-8")
    assert 'id="mobileTabbar"' in html
    assert 'id="mobileBackBtn"' in html
    assert "font-size: 16px;" in html
    assert "let attachPageContext = false;" in app_js
    assert "buildConversationHistory(" in app_js
    assert "reconnectNow(" in app_js and "async reconnectNow(" in peer_js
    assert ".innerHTML" not in app_js
