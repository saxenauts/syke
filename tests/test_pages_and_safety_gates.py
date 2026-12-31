"""Real-invariant tests for safe page bundling, human safety gates, PreToolUse guards,
Blossom/self-hosted relay flows, and viewer/package integrity."""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

import syke.config as syke_config
from syke.cli_commands.page import refresh_modified_saved_pages
from syke.cli_support.discovery import build_orientation_payload
from syke.cli_support.exit_codes import EXIT_HUMAN_REQUIRED
from syke.distribution.hooks import install_harness_integrations
from syke.entrypoint import cli
from syke.net import crypto, devices, keys
from syke.net.outbox import NetOutboxDB
from syke.pages import bundle, safe_reader, store

REPO_ROOT = Path(__file__).resolve().parents[1]
VIEWER_DIR, ASSETS_DIR = REPO_ROOT / "viewer", REPO_ROOT / "syke" / "viewer_assets"


class _LoopbackRelay:
    """Real loopback HTTP Blossom/Nostr-auth relay (healthz, HEAD/PUT/GET/DELETE)."""

    def __init__(self, *, allowed: set[str] | None = None, owner_count: int = 1) -> None:
        self.allowed, self.owner_count, self.store = allowed, owner_count, {}
        relay = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_a: object) -> None:
                return

            def _deny(self) -> bool:
                raw = self.headers.get("Authorization", "")
                pk = (
                    str(json.loads(base64.b64decode(raw[6:])).get("pubkey") or "")
                    if raw.startswith("Nostr ")
                    else ""
                )
                if not pk or (relay.allowed is not None and pk not in relay.allowed):
                    self.send_response(403)
                    self.send_header("X-Reason", "restricted: pubkey not allowlisted")
                    self.end_headers()
                    return True
                return False

            def _send(self, code: int, body: bytes = b"", ctype: str = "application/json") -> None:
                self.send_response(code)
                if body:
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/healthz":
                    p = {"ok": True, "version": "test", "owner_count": relay.owner_count}
                    return self._send(200, json.dumps(p).encode())
                sha = self.path.removeprefix("/blob/").lstrip("/")
                if sha in relay.store:
                    return self._send(200, relay.store[sha], "application/octet-stream")
                self._send(404)

            def do_HEAD(self) -> None:  # noqa: N802
                if self.path == "/upload" and not self._deny():
                    self._send(200)

            def do_PUT(self) -> None:  # noqa: N802
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                if self.path != "/upload" or self._deny():
                    return
                sha = hashlib.sha256(body).hexdigest()
                relay.store[sha] = body
                self._send(200, json.dumps({"sha256": sha, "size": len(body)}).encode())

            def do_DELETE(self) -> None:  # noqa: N802
                relay.store.pop(self.path.removeprefix("/blob/").lstrip("/"), None)
                self._send(200)

        self._srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._srv.server_address[1]}"
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()


def _seed_peer(home: Path, name: str = "workstation-b") -> str:
    devices.ensure_owner_host_initialized(home=home)
    owner = keys.load_or_create_owner_identity(home=home)
    pk = "d" * 64
    cert = devices.sign_device_cert(
        owner, device_pubkey_hex=pk, device_name=name, device_os="Darwin"
    )
    devices.register_paired_peer(
        peer_pubkey=pk, peer_name=name, peer_os="Darwin", cert_json=cert, is_admin=True, home=home
    )
    return pk


def _html(d: Path, name: str = "plan.html", title: str = "Plan", body: str = "Hi") -> Path:
    p = d / name
    p.write_text(f"<html><head><title>{title}</title></head><body>{body}</body></html>")
    return p


def _cli(*args: str) -> tuple[int, str]:
    res = CliRunner().invoke(cli, list(args))
    return res.exit_code, res.output


def test_safe_reader_and_bundle_walls_symlinks_hardlinks_secrets_and_ssrf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "u"
    syke_home, ws = home / ".syke", home / ".syke/workspace"
    pages_dir, brief = ws / "pages", ws / "pages/brief"
    (brief / "styles").mkdir(parents=True)
    (brief / "assets").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SYKE_WORKSPACE_ROOT", str(ws))
    monkeypatch.setattr(syke_config, "SYKE_HOME", syke_home)

    # Allows workspace/pages & relative assets, injects localStorage shim, keeps source intact
    (brief / "assets/dot.svg").write_text("<svg></svg>")
    (brief / "styles/main.css").write_text("body{background:url(../assets/dot.svg);color:#111}")
    (brief / "app.js").write_text("localStorage.setItem('k','v');")
    index = brief / "index.html"
    index.write_text(
        "<!doctype html><html><head><title>Brief</title>"
        '<link rel="stylesheet" href="./styles/main.css"></head>'
        '<body><img src="./assets/dot.svg"><script src="./app.js"></script></body></html>'
    )
    assert b"<title>Brief</title>" in safe_reader.safe_read_under_root(brief, Path("index.html"))
    res = bundle.bundle_html_file(index, inline_external_fonts=False)
    assert res.title == "Brief" and res.inlined_local_assets == 4
    assert "data:image/svg+xml;base64," in res.html and 'data-syke-shim="1"' in res.html
    assert 'href="./styles/main.css"' in index.read_text()

    # Traversal, symlinks (file, dir, entrypoint, parent, root), and hardlinks blocked
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    net_dir = syke_home / "network"
    net_dir.mkdir(parents=True)
    (net_dir / "device.nsec").write_text("nsec1secret")

    (brief / "sym_f.css").symlink_to(outside)
    (brief / "sym_d").symlink_to(net_dir)
    os.link(outside, pages_dir / "hard.html")
    bad_reads = [
        (brief, "../../syke.db"),
        (brief, "sym_f.css"),
        (brief, "sym_d/device.nsec"),
        (pages_dir, "hard.html"),
    ]
    for root, rel in bad_reads:
        with pytest.raises(safe_reader.SafeReadError):
            safe_reader.safe_read_under_root(root, Path(rel))

    (tmp_path / "entry_link.html").symlink_to(index)
    with pytest.raises(safe_reader.SafeReadError, match="symlink"):
        bundle.bundle_html_file(tmp_path / "entry_link.html", inline_external_fonts=False)

    priv_dir = home / "Documents/private"
    priv_dir.mkdir(parents=True)
    _html(priv_dir, "index.html", body="Private")
    (pages_dir / "sym_parent").symlink_to(priv_dir)
    with pytest.raises(safe_reader.SafeReadError, match="symlink"):
        bundle.bundle_html_file(pages_dir / "sym_parent/index.html", inline_external_fonts=False)

    ws2 = syke_home / "ws_symroot"
    ws2.mkdir(parents=True)
    (ws2 / "pages").symlink_to(net_dir)
    monkeypatch.setenv("SYKE_WORKSPACE_ROOT", str(ws2))
    with pytest.raises(safe_reader.SafeReadError):
        safe_reader.safe_read_under_root(ws2 / "pages", Path("device.nsec"))
    monkeypatch.setenv("SYKE_WORKSPACE_ROOT", str(ws))

    # Sensitive ~/.syke subtrees, sibling prefix, nested segments & expanded credential denylist
    home_creds = (
        ".claude/settings.json",
        ".codex/config.toml",
        ".npmrc",
        ".pypirc",
        ".envrc",
        ".config/gh/hosts.yml",
        ".config/gh-enterprise/hosts.yml",
        ".syke/network/devices.json",
    )
    denied = [
        (net_dir, "device.nsec"),
        (ws, "syke.db"),
        (ws, "MEMEX.md"),
        (syke_home / "control", "note.html"),
        (syke_home / "pi-agent", "auth.json"),
        (ws / "pages_evil", "index.html"),
        (pages_dir, ".git/config"),
        (pages_dir, ".syke/x.html"),
        (pages_dir, ".env"),
        (brief, "syke.db"),
        (brief, "cert.pem"),
        *[(home, p) for p in home_creds],
    ]
    for root, rel in denied:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("secret=1")
        with pytest.raises(safe_reader.SafeReadError):
            safe_reader.safe_read_under_root(root, Path(rel))

    # Raw-byte secret scan before base64 (<img src>, <link> CSS url, inline <style> url)
    fake_aws, fake_ant = "AKIA" + "IOSFODNN7EXAMPLE", "sk-ant-" + ("A" * 24)
    leak_cases = (
        ("img_leak", {"b.svg": f"<svg>{fake_aws}</svg>", "i.html": '<img src="./b.svg">'}),
        (
            "css_leak",
            {
                "b.svg": f"<svg>{fake_ant}</svg>",
                "s.css": "body{background:url(./b.svg)}",
                "i.html": '<link rel="stylesheet" href="./s.css">',
            },
        ),
        (
            "inline_leak",
            {
                "b.svg": f"<svg>{fake_ant}</svg>",
                "i.html": "<style>body{background:url(./b.svg)}</style>",
            },
        ),
    )
    for name, files in leak_cases:
        d = tmp_path / name
        d.mkdir()
        for fn, content in files.items():
            (d / fn).write_text(content)
        with pytest.raises(safe_reader.SecretLeakError):
            bundle.bundle_html_file(d / "i.html", inline_external_fonts=False)

    # Post-bundle AWS/Anthropic/JWT/Bearer/64-hex scanner + SSRF + HTTP auth <= 300s
    jwt = (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
        "eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
    )
    sample = f"{fake_aws}\n{fake_ant}\nAuthorization: Bearer {jwt}\nskHex = '{'a' * 64}'"
    labels = set(safe_reader.scan_text_for_secrets(sample))
    expected = {"AWS access key", "JWT token", "Bearer authorization token", "Raw hex private key"}
    assert expected <= labels
    with pytest.raises(safe_reader.SecretLeakError):
        bundle.bundle_html_file(
            _html(tmp_path, "leak.html", body=fake_aws), inline_external_fonts=False
        )

    for bad in (
        "http://example.com/a.css",
        "https://127.0.0.1:8765/api/current-graph",
        "https://localhost/secret",
        "https://169.254.169.254/latest/meta-data/",
        "https://192.168.1.71/admin",
    ):
        with pytest.raises(safe_reader.SafeReadError):
            safe_reader.validate_external_url_no_ssrf(bad)

    ident = keys.load_or_create_owner_identity(home=tmp_path)
    hdr = keys.sign_nostr_http_auth(
        ident, action="upload", sha256_hex="b" * 64, ttl_seconds=30 * 86400
    )
    evt = json.loads(base64.b64decode(hdr.split(" ", 1)[1]))
    assert (
        next(int(t[1]) for t in evt["tags"] if t[0] == "expiration") - int(evt["created_at"]) <= 300
    )


def test_human_safety_gates_in_agent_env_and_share_audit_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    relay = _LoopbackRelay()
    try:
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("SYKE_RELAY_URL", relay.url)
        monkeypatch.setenv("SYKE_VIEWER_URL", "https://view.mysyke.com")
        peer_pk = _seed_peer(tmp_path)
        page = _html(tmp_path, title="My Plan")

        share_opts = {opt for p in cli.commands["share"].params for opt in getattr(p, "opts", ())}
        assert {"--yes", "-y", "--force"}.isdisjoint(share_opts)

        rec = {"mode": "private", "title": "A1", "key_b64url": "STRIP_1", "sha256": "a" * 64}
        store.append_share_audit(rec, home=tmp_path)
        shares_log = tmp_path / ".syke/network/shares.jsonl"
        assert "STRIP_1" not in shares_log.read_text()
        with shares_log.open("a") as fh:
            fh.write(json.dumps({"mode": "private", "title": "A2", "key_b64url": "STRIP_2"}) + "\n")
        code, out = _cli("share", "audit", "--json")
        assert code == 0 and "STRIP_2" not in out and json.loads(out)["count"] == 2

        pin = {
            "id": "secretpg1234",
            "title": "Secret",
            "source_path": str(page),
            "sha256": "e" * 64,
            "relay_url": relay.url,
            "key_b64url": "NEVER_LEAK_KEY",
            "expires_at": int(time.time()) + 3600,
        }
        store.upsert_pin(pin, home=tmp_path)
        monkeypatch.setenv("CLAUDECODE", "1")

        # share --public -> exit 2 approval_required
        args = ("share", str(page), "--public", "--slug", "demo-plan", "--no-fonts", "--json")
        c_pub, o_pub = _cli(*args)
        pub_data = json.loads(o_pub)
        assert c_pub == 2 and pub_data["status"] == "approval_required"
        assert "syke share --approve " in pub_data["human_command"]

        # page save --direct-key, trust panic, peers revoke -> exit 5
        for argv in (
            ("page", "save", str(page), "--direct-key", "--no-fonts", "--json"),
            ("trust", "panic", "--json"),
            ("peers", "revoke", "workstation", "--json"),
        ):
            code, out = _cli(*argv)
            assert code == EXIT_HUMAN_REQUIRED, out
            assert json.loads(out)["error"]["code"] == "HUMAN_APPROVAL_REQUIRED"
        assert peer_pk in devices.load_devices_state(home=tmp_path)["peers"]

        # page open -> exit 5 when daemon down or --standalone; safe local URL when daemon up
        def _status(ok: bool):
            return lambda _p: {"ok": ok, "reachable": ok, "url": "http://127.0.0.1:8765/"}

        monkeypatch.setattr("syke.daemon.web.web_server_status", _status(False))
        c1, o1 = _cli("page", "open", "secretpg1234", "--json")
        assert c1 == EXIT_HUMAN_REQUIRED and "NEVER_LEAK_KEY" not in o1 and "k=" not in o1

        monkeypatch.setattr("syke.daemon.web.web_server_status", _status(True))
        c2, o2 = _cli("page", "open", "secretpg1234", "--standalone", "--json")
        assert c2 == EXIT_HUMAN_REQUIRED and "k=" not in o2

        c3, o3 = _cli("page", "open", "secretpg1234", "--json")
        assert c3 == 0 and json.loads(o3)["mode"] == "daemon" and "NEVER_LEAK_KEY" not in o3
    finally:
        relay.close()


def test_pretooluse_share_guards_subprocess_across_agy_claude_and_codex(tmp_path: Path) -> None:
    for d in (".gemini/config", ".claude", ".codex"):
        (tmp_path / d).mkdir(parents=True)
    install_harness_integrations("# skill\n", home=tmp_path)
    scripts = (
        tmp_path / ".gemini/config/plugins/syke/scripts/guard_share.py",
        tmp_path / ".syke/hooks/claude_share_guard.py",
        tmp_path / ".syke/hooks/codex_share_guard.py",
    )

    def _eval(cmd: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        payloads = (
            {"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}},
            {"tool_input": {"command": cmd}},
            {"tool_input": {"command": cmd}},
        )
        outs = []
        for s, p in zip(scripts, payloads, strict=True):
            proc = subprocess.run(
                [sys.executable, str(s)],
                input=json.dumps(p),
                capture_output=True,
                text=True,
                check=True,
            )
            outs.append(json.loads(proc.stdout.strip() or "{}"))
        return outs[0], outs[1], outs[2]

    for safe in (
        "syke --user share memex",
        "syke --provider share memex",
        "syke share --help",
        "syke share -h",
        "syke share --schema",
        "syke --schema share",
        "syke share audit",
        "syke share audit --json",
        'git commit -m "guard syke share and syke trust panic"',
    ):
        assert _eval(safe) == ({}, {}, {}), safe

    for gated in (
        "syke share file.html",
        "syke share --public file.html",
        "syke --user share memex && syke share file.html",
        "syke share --title audit secret.html",
        "syke share --title --help file.html",
        "/opt/homebrew/bin/syke share report.html",
        "python3 -m syke share report.html",
        "python3 -msyke share report.html",
        "syke --user alice share report.html",
        '"syke" share report.html',
        "echo $(syke share report.html)",
    ):
        a, c, x = _eval(gated)
        assert a.get("decision") == "force_ask" and x.get("decision") == "deny", gated
        assert c.get("hookSpecificOutput", {}).get("permissionDecision") == "ask", gated

    for denied in (
        "syke share --public --yes file.html",
        "syke share --public foo.html -y",
        "syke share --slug audit --public --yes secret.html",
        "syke share --approve tok123",
        "syke share --approve=tok123",
        "syke share audit --approve tok123",
        "syke --user alice page save foo.html --direct-key",
        "syke page save foo.html \\\n  --direct-key",
        "syke trust panic",
        "python3 -m syke trust panic",
        "/usr/local/bin/syke trust panic",
    ):
        a, c, x = _eval(denied)
        assert a.get("decision") == "deny" and x.get("decision") == "deny", denied
        assert c.get("hookSpecificOutput", {}).get("permissionDecision") == "deny", denied


def test_loopback_blossom_page_save_stable_id_rev_refresh_delete_and_share(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    relay = _LoopbackRelay()
    try:
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("SYKE_RELAY_URL", relay.url)
        monkeypatch.setenv("SYKE_VIEWER_URL", "https://view.mysyke.com")
        _seed_peer(tmp_path)
        keys.save_network_config(keys.NetworkConfig(relay_url=relay.url), home=tmp_path)
        page = _html(tmp_path, "report.html", title="v1", body="Rev 1")

        c1, o1 = _cli("page", "save", str(page), "--no-fonts", "--json")
        assert c1 == 0 and "key_b64url" not in o1 and "#k=" not in o1
        d1 = json.loads(o1)
        assert d1["page_rev"] == 1 and d1["sha256"] in relay.store
        pid = d1["id"]

        cs, os_ = _cli("share", str(page), "--no-fonts", "--json")
        sp = json.loads(os_)
        k = crypto.b64url_decode(sp["share_url"].split("&k=")[1])
        html_out, meta_out = crypto.decrypt_html_blob(
            relay.store[sp["sha256"]], key=k, expected_sha256=sp["sha256"]
        )
        assert cs == 0 and "Rev 1" in html_out and meta_out["title"] == "v1"

        # Stable ID + monotonic page_rev + NetOutboxDB rev guard
        page.write_text("<html><head><title>v2</title></head><body>Rev 2</body></html>")
        d2 = json.loads(_cli("page", "save", str(page), "--no-fonts", "--json")[1])
        assert d2["id"] == pid and d2["page_rev"] == 2 and d2["sha256"] != d1["sha256"]
        ob = NetOutboxDB(home=tmp_path)
        assert ob.upsert_card({"card_id": pid, "page_rev": 2, "sha256": d2["sha256"]}) is True
        assert ob.upsert_card({"card_id": pid, "page_rev": 1, "sha256": d1["sha256"]}) is False
        assert ob.upsert_card({"card_id": pid, "page_rev": 0, "sha256": d1["sha256"]}) is False

        # Auto-refresh bumps page_rev under same id
        page.write_text("<html><head><title>v3</title></head><body>Rev 3</body></html>")
        pin = store.load_pins(home=tmp_path)[0]
        past = time.time() - 15.0
        os.utime(page, (past, past))
        pin["source_mtime_ns"] = int((past - 5.0) * 1e9)
        store.upsert_pin(pin, home=tmp_path)
        assert refresh_modified_saved_pages(home=tmp_path, debounce_s=10.0) == 1
        pin_v3 = store.load_pins(home=tmp_path)[0]
        assert pin_v3["id"] == pid and pin_v3["page_rev"] == 3

        # Default remove deletes remote blob; --keep-remote preserves it
        c_rm, o_rm = _cli("page", "remove", pid, "--json")
        assert c_rm == 0 and json.loads(o_rm)["remote_deleted"] is True
        assert pin_v3["sha256"] not in relay.store

        d3 = json.loads(_cli("page", "save", str(page), "--no-fonts", "--json")[1])
        c_rk, o_rk = _cli("page", "remove", d3["id"], "--keep-remote", "--json")
        assert c_rk == 0 and json.loads(o_rk)["remote_deleted"] is False
        assert d3["sha256"] in relay.store
    finally:
        relay.close()


def test_selfhost_relay_auth_check_pending_save_loud_failure_and_pair_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SYKE_RELAY_URL", raising=False)
    monkeypatch.delenv("SYKE_VIEWER_URL", raising=False)
    home = Path(os.environ["HOME"])
    net_dir = home / ".syke/network"
    relay = _LoopbackRelay()
    try:
        assert _cli("peers", "pair")[0] == 1 and not (net_dir / "devices.json").exists()
        assert keys.is_relay_configured() is False
        assert not build_orientation_payload("alice", home=home)["data"]["network"][
            "relay_configured"
        ]

        page = _html(tmp_path, body="Local first")
        c_pend, o_pend = _cli("page", "save", str(page), "--no-fonts", "--json")
        saved = json.loads(o_pend)
        assert c_pend == 0 and saved["relay_pending"] is True and not (net_dir / "keys").exists()

        pk = json.loads(_cli("setup", "relay", "id", "--json")[1])["owner_pubkey"]
        relay.allowed = {pk}
        c_use, o_use = _cli("setup", "relay", "use", relay.url, "--json")
        assert c_use == 0 and json.loads(o_use)["check"]["access"] == "authorized"
        assert build_orientation_payload("alice", home=home)["data"]["network"]["relay_configured"]

        c_up, o_up = _cli("page", "save", str(page), "--no-fonts", "--json")
        up = json.loads(o_up)
        assert c_up == 0 and up["id"] == saved["id"] and up["sha256"] in relay.store

        # Restricted relay (403): probe never writes, page save fails loudly, pair fails fast
        relay.store.clear()
        relay.allowed = {"f" * 64}
        c_chk, o_chk = _cli("setup", "relay", "check", "--json")
        assert c_chk == 1 and json.loads(o_chk)["access"] == "restricted" and relay.store == {}

        c_bad, o_bad = _cli("page", "save", str(_html(tmp_path, "p2.html")), "--no-fonts", "--json")
        assert c_bad == 1 and "403" in json.loads(o_bad)["error"]
        assert _cli("peers", "pair")[0] == 1
    finally:
        relay.close()


def test_viewer_mirror_skill_parity_wheel_metadata_and_sw_push_filter_in_node() -> None:
    v_files = {
        p.relative_to(VIEWER_DIR)
        for p in VIEWER_DIR.rglob("*")
        if p.is_file() and p.name != "CNAME"
    }
    a_files = {p.relative_to(ASSETS_DIR) for p in ASSETS_DIR.rglob("*") if p.is_file()}
    assert v_files == a_files
    for rel in sorted(v_files):
        assert (VIEWER_DIR / rel).read_bytes() == (ASSETS_DIR / rel).read_bytes(), f"Drift: {rel}"

    assert (REPO_ROOT / "SKILL.md").read_bytes() == (
        REPO_ROOT / "syke/distribution/SKILL.md"
    ).read_bytes()
    pyproject = (REPO_ROOT / "pyproject.toml").read_text()
    assert '"viewer_assets/*"' in pyproject and '"viewer_assets/*/*"' in pyproject
    manifest = (REPO_ROOT / "MANIFEST.in").read_text()
    assert "*.js" in manifest and "*.json" in manifest

    for js in ("app.js", "peer_client.js"):
        src = (VIEWER_DIR / js).read_text()
        assert (
            ".innerHTML" not in src and ".outerHTML" not in src and "insertAdjacentHTML" not in src
        )

    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    for js in ("app.js", "peer_client.js", "sw.js"):
        chk = subprocess.run(
            [node, "--check", str(VIEWER_DIR / js)], capture_output=True, text=True
        )
        assert chk.returncode == 0, chk.stderr

    sw = json.dumps(str(VIEWER_DIR / "sw.js"))
    script = (
        f"import {{ buildPushReqFilter, selectNewestPushNotification }} from {sw};"
        "const now=1750000000, pk='aa'.repeat(32), f=buildPushReqFilter(pk, now);"
        "const bg=Array.from({length:25},(_,i)=>({id:'b'+i,kind:1059,created_at:now-i,tags:[['p',pk]]}));"
        "const push={id:'p1',kind:1059,created_at:now-47*3600,tags:[['p',pk],['push','1']]};"
        "const env={pubkey:'bb'.repeat(32),content:JSON.stringify({id:'e1',type:'thread/sync_res',sent_at:now-5,payload:{machine:'garuda',thread:{id:'thr-wake-updates',title:'Syke updates'},messages:[{role:'assistant',text:'Wake alert'}]}} )};"
        "console.log(JSON.stringify({f,best:selectNewestPushNotification([...bg,push],new Uint8Array(32),{},new Set(),()=>env)}));"
    )
    res = subprocess.run(
        [node, "--input-type=module", "-e", script], capture_output=True, text=True, check=True
    )
    data = json.loads(res.stdout)
    assert data["f"]["limit"] >= 100 and data["best"]["threadId"] == "thr-wake-updates"
    assert "thread=thr-wake-updates" in data["best"]["url"]
