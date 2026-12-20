"""Local web pages, sealed sandbox, peers/ask APIs, pairing and security tests."""

from __future__ import annotations

import hashlib
import http.server
import json
import socket
import stat
import sys
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from nostr_sdk import Event, Keys

from syke.cli_commands.web import web as web_cli_cmd
from syke.daemon.daemon import SykeDaemon
from syke.daemon.web import (
    SykeWebServer,
    _PageHtmlCache,
    read_web_session_token,
    web_session_token_path,
)
from syke.llm.backends import AskEvent
from syke.net.crypto import encrypt_html_blob
from syke.net.devices import (
    ensure_owner_host_initialized,
    load_devices_state,
    load_or_create_device_identity,
    register_paired_peer,
    save_devices_state,
    sign_device_cert,
)
from syke.net.keys import NetworkConfig, load_or_create_owner_identity, save_network_config
from syke.net.outbox import NetOutboxDB
from syke.net.pairing import PairingInvite
from syke.net.peer_state import PeerStateDB
from syke.net.protocol import ValidatedEnvelope, unwrap_gift_wrap
from syke.net.sync import execute_remote_ask_job
from syke.pages.store import upsert_pin


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _http_call(
    url: str,
    *,
    method: str = "GET",
    body: dict[str, Any] | bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    data: bytes | None
    if isinstance(body, dict):
        data = json.dumps(body).encode("utf-8")
    else:
        data = body
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, hdrs, resp.read()
    except urllib.error.HTTPError as err:
        hdrs = {k.lower(): v for k, v in err.headers.items()} if err.headers else {}
        return err.code, hdrs, err.read()


@contextmanager
def _mock_blossom_server():
    store: dict[str, bytes] = {}
    hits: dict[str, int] = {"get": 0, "delete": 0}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            hits["get"] += 1
            sha = self.path.removeprefix("/blob/").lstrip("/")
            blob = store.get(sha)
            if blob is None:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(blob)))
            self.end_headers()
            self.wfile.write(blob)

        def do_PUT(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            if self.path == "/upload":
                sha = hashlib.sha256(raw).hexdigest()
                store[sha] = raw
                payload = json.dumps({"sha256": sha, "size": len(raw)}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            self.send_response(404)
            self.end_headers()

        def do_DELETE(self) -> None:  # noqa: N802
            hits["delete"] += 1
            sha = self.path.removeprefix("/blob/").lstrip("/")
            store.pop(sha, None)
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{port}", store, hits
    finally:
        srv.shutdown()
        srv.server_close()


@contextmanager
def _start_web(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    local_ask_fn=None,
    pair_requires_session: bool | None = None,
    ask_max_parallel: int | None = None,
):
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    html_path = tmp_path / "index.html"
    html_path.write_text(
        "<!doctype html><html><head></head><body>ok</body></html>", encoding="utf-8"
    )
    port = _free_port()
    srv = SykeWebServer(
        "tester",
        port,
        html_path,
        local_ask_fn=local_ask_fn,
        pair_requires_session=pair_requires_session,
        ask_max_parallel=ask_max_parallel,
    )
    assert srv.start() is True
    try:
        yield srv, f"http://127.0.0.1:{port}", home
    finally:
        srv.stop()


# ─── 1. Unified Pages, Server-Side Decrypt, SSRF & Sealed Sandbox ───────────


def test_pages_list_content_local_bundle_blossom_ssrf_and_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _mock_blossom_server() as (relay_url, blob_store, hits):
        with _start_web(tmp_path, monkeypatch, pair_requires_session=False) as (_srv, base, home):
            ensure_owner_host_initialized(home=home)
            save_network_config(NetworkConfig(relay_url=relay_url), home=home)
            state = load_devices_state(home=home)
            state["this_device"]["name"] = "alpha-box"
            save_devices_state(state, home=home)

            now = int(time.time())
            # 1) Local pin with existing source_path & 0 external fonts -> fast offline bundle
            local_html = home / "notes.html"
            local_html.write_text(
                "<!doctype html><html><head><title>Local Note</title></head>"
                "<body><p>Offline Fast Path</p></body></html>",
                encoding="utf-8",
            )
            local_enc = encrypt_html_blob(
                "<html><body>Blossom fallback copy</body></html>",
                title="Local Note",
                source_ref="alpha-box://notes.html",
            )
            blob_store[local_enc.sha256] = local_enc.ciphertext
            upsert_pin(
                {
                    "id": "localpage01",
                    "page_rev": 2,
                    "title": "Local Note",
                    "source_path": str(local_html),
                    "source_machine": "alpha-box",
                    "sha256": local_enc.sha256,
                    "relay_url": relay_url,
                    "inlined_external_fonts": 0,
                    "updated_at": now,
                    "expires_at": now + 3600,
                    "key_b64url": local_enc.key_b64url,
                },
                home=home,
            )

            # 2) Synced remote page (decryption via Blossom + cached on second read)
            remote_enc = encrypt_html_blob(
                "<!doctype html><html><head><title>Remote Map</title></head>"
                "<body><h1>Decrypted Server-Side</h1></body></html>",
                title="Remote Map",
                source_ref="beta://map.html",
            )
            blob_store[remote_enc.sha256] = remote_enc.ciphertext
            outbox = NetOutboxDB(home=home)
            outbox.upsert_card(
                {
                    "card_id": "remotepage1",
                    "page_rev": 3,
                    "title": "Remote Map",
                    "source_machine": "beta",
                    "source_ref": "beta://map.html",
                    "sha256": remote_enc.sha256,
                    "relay_url": relay_url,
                    "key_b64url": remote_enc.key_b64url,
                    "cached": True,
                    "expires_at": now + 3600,
                }
            )

            # 3) Collision test: same page_id where synced card has HIGHER page_rev (5 > 2)
            collide_html = home / "collide.html"
            collide_html.write_text("<html><body>Old Local Rev 2</body></html>", encoding="utf-8")
            newer_enc = encrypt_html_blob(
                "<!doctype html><html><body>Newer Synced Rev 5</body></html>",
                title="Collision Newer",
                source_ref="beta://col.html",
            )
            blob_store[newer_enc.sha256] = newer_enc.ciphertext
            upsert_pin(
                {
                    "id": "collide001",
                    "page_rev": 2,
                    "title": "Collision Old",
                    "source_path": str(collide_html),
                    "source_machine": "alpha-box",
                    "sha256": local_enc.sha256,
                    "relay_url": relay_url,
                    "inlined_external_fonts": 0,
                    "updated_at": now - 10,
                    "expires_at": now + 3600,
                    "key_b64url": local_enc.key_b64url,
                },
                home=home,
            )
            outbox.upsert_card(
                {
                    "card_id": "collide001",
                    "page_rev": 5,
                    "title": "Collision Newer",
                    "source_machine": "beta",
                    "source_ref": "beta://col.html",
                    "sha256": newer_enc.sha256,
                    "relay_url": relay_url,
                    "key_b64url": newer_enc.key_b64url,
                    "cached": True,
                    "expires_at": now + 3600,
                }
            )

            # 4) SSRF trap card pointing to AWS metadata IP (not in configured relays)
            outbox.upsert_card(
                {
                    "card_id": "ssrfpage01",
                    "page_rev": 1,
                    "title": "SSRF Trap",
                    "source_machine": "evil",
                    "source_ref": "evil://trap.html",
                    "sha256": remote_enc.sha256,
                    "relay_url": "http://169.254.169.254",
                    "key_b64url": remote_enc.key_b64url,
                    "cached": True,
                    "expires_at": now + 3600,
                }
            )

            # 5) Expired pin -> must not appear and must 404 on content
            expired_html = home / "expired.html"
            expired_html.write_text("<html><body>Expired</body></html>", encoding="utf-8")
            upsert_pin(
                {
                    "id": "expired001",
                    "page_rev": 1,
                    "title": "Expired",
                    "source_path": str(expired_html),
                    "source_machine": "alpha-box",
                    "sha256": local_enc.sha256,
                    "relay_url": relay_url,
                    "updated_at": now - 7200,
                    "expires_at": now - 10,
                    "key_b64url": local_enc.key_b64url,
                },
                home=home,
            )

            # 6) Local pin with secret in disk file -> falls back cleanly to Blossom blob
            secret_html = home / "secret_fallback.html"
            secret_html.write_text(
                "<html><body>" + "ghp_" + "1234567890abcdef1234567890abcdef1234</body></html>",
                encoding="utf-8",
            )
            fallback_enc = encrypt_html_blob(
                "<!doctype html><html><body>Clean Blossom Fallback</body></html>",
                title="Fallback Page",
                source_ref="alpha-box://secret_fallback.html",
            )
            blob_store[fallback_enc.sha256] = fallback_enc.ciphertext
            upsert_pin(
                {
                    "id": "fallback01",
                    "page_rev": 1,
                    "title": "Fallback Page",
                    "source_path": str(secret_html),
                    "source_machine": "alpha-box",
                    "sha256": fallback_enc.sha256,
                    "relay_url": relay_url,
                    "inlined_external_fonts": 0,
                    "updated_at": now,
                    "expires_at": now + 3600,
                    "key_b64url": fallback_enc.key_b64url,
                },
                home=home,
            )

            # GET /api/pages is key-free and unified
            st, hdrs, raw = _http_call(f"{base}/api/pages")
            assert st == 200
            assert "frame-src 'self'" in hdrs["content-security-policy"]
            assert "frame-ancestors 'none'" in hdrs["content-security-policy"]
            assert hdrs["cross-origin-opener-policy"] == "same-origin"
            pages_resp = json.loads(raw)
            assert pages_resp["ok"] is True
            assert pages_resp["this_machine"] == "alpha-box"
            assert "key_b64url" not in raw.decode("utf-8")
            assert local_enc.key_b64url not in raw.decode("utf-8")
            assert remote_enc.key_b64url not in raw.decode("utf-8")
            ids = {p["id"] for p in pages_resp["pages"]}
            assert {"localpage01", "remotepage1", "collide001", "ssrfpage01"} <= ids
            assert "expired001" not in ids

            # Local pin renders offline without hitting Blossom; JSON-only + nosniff
            st, hdrs, raw = _http_call(f"{base}/api/pages/localpage01/content")
            assert st == 200
            assert hdrs["content-type"].startswith("application/json")
            assert hdrs["x-content-type-options"] == "nosniff"
            assert "no-store" in hdrs["cache-control"]
            body = json.loads(raw)
            assert body["ok"] is True
            assert body["origin"] == "local"
            assert body["page_rev"] == 2
            assert "Offline Fast Path" in body["html"]
            assert "key_b64url" not in body
            assert hits["get"] == 0

            # Case-insensitive page ID & >=8-char SHA-256 prefix lookup resolve cleanly
            st_upper, _, raw_upper = _http_call(f"{base}/api/pages/LOCALPAGE01/content")
            assert st_upper == 200
            assert json.loads(raw_upper)["id"] == "localpage01"

            sha_prefix = remote_enc.sha256[:10].upper()
            st_pref, _, raw_pref = _http_call(f"{base}/api/pages/{sha_prefix}/content")
            assert st_pref == 200
            assert json.loads(raw_pref)["id"] == "remotepage1"
            assert hits["get"] == 1

            # Synced page decrypts server-side via Blossom, then hits LRU cache on 2nd request
            st, _hdrs, raw = _http_call(f"{base}/api/pages/remotepage1/content")
            assert st == 200
            body_r = json.loads(raw)
            assert body_r["origin"] == "synced"
            assert body_r["page_rev"] == 3
            assert "Decrypted Server-Side" in body_r["html"]
            assert "key_b64url" not in body_r
            assert hits["get"] == 1  # already cached from SHA-prefix lookup

            st2, _hdrs2, raw2 = _http_call(f"{base}/api/pages/REMOTEPAGE1/content")
            assert st2 == 200
            assert json.loads(raw2)["html"] == body_r["html"]
            assert hits["get"] == 1  # served from bounded LRU cache

            # Collision picks highest page_rev (synced rev 5 > local rev 2)
            st_col, _, raw_col = _http_call(f"{base}/api/pages/collide001/content")
            assert st_col == 200
            col_body = json.loads(raw_col)
            assert col_body["page_rev"] == 5
            assert col_body["origin"] == "synced"
            assert "Newer Synced Rev 5" in col_body["html"]

            # SSRF relay_url rejected with 403
            st_ssrf, _, raw_ssrf = _http_call(f"{base}/api/pages/ssrfpage01/content")
            assert st_ssrf == 403
            assert "unsafe relay_url" in json.loads(raw_ssrf)["error"].lower()

            # Local pin with secret on disk falls back to Blossom blob cleanly
            st_fb, _, raw_fb = _http_call(f"{base}/api/pages/fallback01/content")
            assert st_fb == 200
            assert "Clean Blossom Fallback" in json.loads(raw_fb)["html"]

            # Expired & invalid page IDs
            st_exp, _, _ = _http_call(f"{base}/api/pages/expired001/content")
            assert st_exp == 404
            st_bad, _, _ = _http_call(f"{base}/api/pages/bad!/content")
            assert st_bad == 400
            st_short, _, _ = _http_call(f"{base}/api/pages/abc/content")
            assert st_short == 400

            # Sealed sandbox frame with dedicated CSP + CORP
            st_sb, hdrs_sb, raw_sb = _http_call(f"{base}/sandbox/frame.html?r=1&n=testnonce")
            assert st_sb == 200
            assert hdrs_sb["content-type"].startswith("text/html")
            assert hdrs_sb["cross-origin-resource-policy"] == "same-origin"
            assert hdrs_sb["x-content-type-options"] == "nosniff"
            assert hdrs_sb["referrer-policy"] == "no-referrer"
            assert "no-store" in hdrs_sb["cache-control"]
            sb_csp = hdrs_sb["content-security-policy"]
            assert "default-src 'none'" in sb_csp
            assert "script-src 'unsafe-inline' 'wasm-unsafe-eval'" in sb_csp
            assert "connect-src 'none'" in sb_csp
            assert "frame-ancestors 'self'" in sb_csp
            assert "syke-render" in raw_sb.decode("utf-8")


def test_page_html_cache_bounds_entries_and_bytes() -> None:
    cache = _PageHtmlCache(max_entries=2, max_bytes=10)
    cache.put(("a", 1), "12345", 5)
    cache.put(("b", 1), "67890", 5)
    assert cache.get(("a", 1)) == "12345"  # refreshes ("a", 1)
    cache.put(("c", 1), "12345", 5)  # evicts LRU ("b", 1)
    assert cache.get(("b", 1)) is None
    assert cache.get(("a", 1)) == "12345"
    assert cache.get(("c", 1)) == "12345"
    assert cache.evict_sha256("A") == 1
    assert cache.get(("a", 1)) is None
    assert cache.get(("c", 1)) == "12345"


def test_page_delete_endpoint_removes_stores_evicts_cache_deletes_blob_queues_sync_and_gates_security(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from syke.pages.store import load_pins

    poked: list[str] = []
    monkeypatch.setattr(
        "syke.daemon.ipc.poke_daemon_net", lambda uid, **_kw: poked.append(uid) or True
    )

    with _mock_blossom_server() as (relay_url, blob_store, hits):
        with _start_web(tmp_path, monkeypatch, pair_requires_session=False) as (srv, base, home):
            owner = load_or_create_owner_identity(home=home)
            ensure_owner_host_initialized(home=home)
            save_network_config(NetworkConfig(relay_url=relay_url), home=home)

            peer_keys = Keys.generate()
            peer_pk = peer_keys.public_key().to_hex()
            cert = sign_device_cert(
                owner, device_pubkey_hex=peer_pk, device_name="phone", device_os="iOS"
            )
            register_paired_peer(
                peer_pubkey=peer_pk,
                peer_name="phone",
                peer_os="iOS",
                cert_json=cert,
                home=home,
            )

            now = int(time.time())
            local_html = home / "keep_me_on_disk.html"
            original_content = (
                "<!doctype html><html><head><title>Keep File</title></head>"
                "<body><p>Original disk file</p></body></html>"
            )
            local_html.write_text(original_content, encoding="utf-8")
            local_enc = encrypt_html_blob(
                original_content,
                title="Keep File",
                source_ref="host://keep_me_on_disk.html",
            )
            blob_store[local_enc.sha256] = local_enc.ciphertext
            upsert_pin(
                {
                    "id": "LocalDel01",
                    "page_rev": 1,
                    "title": "Keep File",
                    "source_path": str(local_html),
                    "source_machine": "host",
                    "sha256": local_enc.sha256,
                    "relay_url": relay_url,
                    "inlined_external_fonts": 0,
                    "updated_at": now,
                    "expires_at": now + 3600,
                    "key_b64url": local_enc.key_b64url,
                },
                home=home,
            )
            outbox = NetOutboxDB(home=home)
            outbox.upsert_card(
                {
                    "card_id": "LocalDel01",
                    "page_rev": 1,
                    "title": "Keep File",
                    "source_machine": "host",
                    "source_ref": "host://keep_me_on_disk.html",
                    "sha256": local_enc.sha256,
                    "relay_url": relay_url,
                    "key_b64url": local_enc.key_b64url,
                    "cached": True,
                    "expires_at": now + 3600,
                }
            )

            # Synced-only page whose relay is offline -> delete still succeeds with remote_warning
            offline_enc = encrypt_html_blob(
                "<!doctype html><html><body>Offline Synced</body></html>",
                title="Offline Card",
                source_ref="beta://offline.html",
            )
            outbox.upsert_card(
                {
                    "card_id": "SyncedOff02",
                    "page_rev": 2,
                    "title": "Offline Card",
                    "source_machine": "beta",
                    "source_ref": "beta://offline.html",
                    "sha256": offline_enc.sha256,
                    "relay_url": "http://127.0.0.1:9",
                    "key_b64url": offline_enc.key_b64url,
                    "cached": True,
                    "expires_at": now + 3600,
                }
            )

            # Populate in-memory HTML cache first
            st_pre, _, _ = _http_call(f"{base}/api/pages/LocalDel01/content")
            assert st_pre == 200

            post_headers = {
                "Origin": base,
                "X-Syke-Local": "1",
                "X-Syke-Pair-Token": srv.web_pair_token,
                "Content-Type": "application/json",
                "Sec-Fetch-Site": "same-origin",
            }

            # Security checks: cross-site Sec-Fetch-Site, missing pair token, wrong Content-Type
            st_xsite, _, _ = _http_call(
                f"{base}/api/pages/LocalDel01/delete",
                method="POST",
                body={},
                headers={**post_headers, "Sec-Fetch-Site": "cross-site"},
            )
            assert st_xsite == 403

            st_notok, _, _ = _http_call(
                f"{base}/api/pages/LocalDel01/delete",
                method="POST",
                body={},
                headers={
                    "Origin": base,
                    "X-Syke-Local": "1",
                    "Content-Type": "application/json",
                    "Sec-Fetch-Site": "same-origin",
                },
            )
            assert st_notok == 403

            st_bad_ct, _, _ = _http_call(
                f"{base}/api/pages/LocalDel01/delete",
                method="POST",
                body=b"{}",
                headers={**post_headers, "Content-Type": "text/plain"},
            )
            assert st_bad_ct == 415

            # Invalid ID -> 400; missing page -> 404
            assert (
                _http_call(
                    f"{base}/api/pages/bad!/delete",
                    method="POST",
                    body={},
                    headers=post_headers,
                )[0]
                == 400
            )
            st_miss, _, raw_miss = _http_call(
                f"{base}/api/pages/missing999/delete",
                method="POST",
                body={},
                headers=post_headers,
            )
            assert st_miss == 404
            assert json.loads(raw_miss)["ok"] is False
            assert "no saved page matching" in json.loads(raw_miss)["error"].lower()

            # Case-insensitive delete removes local pin + synced card, evicts cache, deletes blob,
            # keeps original .html file untouched on disk, queues page/delete, and pokes net
            st_del, _, raw_del = _http_call(
                f"{base}/api/pages/localdel01/delete",
                method="POST",
                body={},
                headers=post_headers,
            )
            assert st_del == 200, raw_del
            del_body = json.loads(raw_del)
            assert del_body == {
                "ok": True,
                "id": "LocalDel01",
                "title": "Keep File",
                "remote_deleted": True,
                "peers_notified": 1,
            }
            assert local_html.is_file()
            assert local_html.read_text(encoding="utf-8") == original_content
            assert load_pins(home=home) == []
            assert all(c["card_id"] != "LocalDel01" for c in outbox.list_cards(include_keys=False))
            assert local_enc.sha256 not in blob_store
            assert hits["delete"] == 1
            assert poked == ["tester"]

            # Cache evicted and content endpoint now returns 404
            assert _http_call(f"{base}/api/pages/LocalDel01/content")[0] == 404

            # Verify queued E2EE page/delete envelope for paired peer
            rows = outbox.pending_outbox()
            assert len(rows) == 1
            _spk, env = unwrap_gift_wrap(peer_keys, Event.from_json(rows[0]["event_json"]))
            assert env["type"] == "page/delete"
            assert env["payload"]["card_id"] == "LocalDel01"
            assert env["payload"]["sha256"] == local_enc.sha256

            # Delete synced-only page by >=8-char SHA prefix while relay is unreachable/blocked:
            # local delete still succeeds and returns remote_warning without failing
            st_off, _, raw_off = _http_call(
                f"{base}/api/pages/{offline_enc.sha256[:10].upper()}/delete",
                method="POST",
                body={},
                headers=post_headers,
            )
            assert st_off == 200, raw_off
            off_body = json.loads(raw_off)
            assert off_body["ok"] is True
            assert off_body["id"] == "SyncedOff02"
            assert off_body["remote_deleted"] is False
            assert off_body["remote_warning"]
            assert outbox.list_cards(include_keys=False) == []

    # Linux session gate: unauthenticated POST /api/pages/<id>/delete -> 401 + unlock_hint
    monkeypatch.setattr("syke.daemon.web.sys.platform", "linux")
    with _start_web(tmp_path / "linux_del", monkeypatch) as (srv_l, base_l, _home_l):
        st_401, _, raw_401 = _http_call(
            f"{base_l}/api/pages/localdel01/delete",
            method="POST",
            body={},
            headers={
                "Origin": base_l,
                "X-Syke-Local": "1",
                "X-Syke-Pair-Token": srv_l.web_pair_token,
                "Content-Type": "application/json",
                "Sec-Fetch-Site": "same-origin",
            },
        )
        assert st_401 == 401
        assert json.loads(raw_401)["unlock_hint"] == (
            "Run syke setup web --open to unlock this local session."
        )


def test_inbound_page_delete_in_sync_cleans_local_pin_case_insensitively_and_relay_blob(
    tmp_path: Path,
) -> None:
    from syke.net.protocol import build_envelope, wrap_envelope
    from syke.net.sync import process_gift_wrap_batch
    from syke.pages.store import load_pins

    with _mock_blossom_server() as (relay_url, blob_store, hits):
        host_home = tmp_path / "host"
        peer_home = tmp_path / "peer"
        host_home.mkdir()
        peer_home.mkdir()

        owner = load_or_create_owner_identity(home=host_home)
        ensure_owner_host_initialized(home=host_home)
        save_network_config(NetworkConfig(relay_url=relay_url), home=host_home)
        host_dev = load_or_create_device_identity(home=host_home, device_name="host")

        peer_dev = load_or_create_device_identity(home=peer_home, device_name="Phone")
        peer_cert = sign_device_cert(
            owner,
            device_pubkey_hex=peer_dev.pubkey_hex,
            device_name="Phone",
            device_os="iOS",
        )
        register_paired_peer(
            peer_pubkey=peer_dev.pubkey_hex,
            peer_name="Phone",
            peer_os="iOS",
            cert_json=peer_cert,
            home=host_home,
        )

        now = int(time.time())
        hosted_file = host_home / "hosted.html"
        hosted_file.write_text("<html><body>Hosted on Mac</body></html>", encoding="utf-8")
        enc1 = encrypt_html_blob(
            "<html><body>Hosted on Mac</body></html>",
            title="Hosted",
            source_ref="host://hosted.html",
        )
        blob_store[enc1.sha256] = enc1.ciphertext
        upsert_pin(
            {
                "id": "HostedPage01",
                "page_rev": 1,
                "title": "Hosted",
                "source_path": str(hosted_file),
                "source_machine": "host",
                "sha256": enc1.sha256,
                "relay_url": relay_url,
                "updated_at": now,
                "expires_at": now + 3600,
                "key_b64url": enc1.key_b64url,
            },
            home=host_home,
        )

        # Second local pin pointing to an offline relay (must NOT fail sync!)
        offline_file = host_home / "offline.html"
        offline_file.write_text("<html><body>Offline Pin</body></html>", encoding="utf-8")
        enc2 = encrypt_html_blob(
            "<html><body>Offline Pin</body></html>",
            title="Offline Pin",
            source_ref="host://offline.html",
        )
        upsert_pin(
            {
                "id": "OfflinePin02",
                "page_rev": 1,
                "title": "Offline Pin",
                "source_path": str(offline_file),
                "source_machine": "host",
                "sha256": enc2.sha256,
                "relay_url": "http://127.0.0.1:9",
                "updated_at": now,
                "expires_at": now + 3600,
                "key_b64url": enc2.key_b64url,
            },
            home=host_home,
        )

        # Also a synced card with mixed case
        outbox = NetOutboxDB(home=host_home)
        outbox.upsert_card(
            {
                "card_id": "MixedCaseCard03",
                "page_rev": 1,
                "title": "Mixed",
                "source_machine": "other",
                "source_ref": "other://m.html",
                "sha256": enc2.sha256,
                "relay_url": relay_url,
                "key_b64url": enc2.key_b64url,
                "cached": True,
                "expires_at": now + 3600,
            }
        )

        # Peer sends page/delete with different casing and empty sha256 for HostedPage01
        gw1 = wrap_envelope(
            peer_dev.keys,
            host_dev.pubkey_hex,
            build_envelope(
                msg_type="page/delete",
                payload={"card_id": "hostedpage01", "sha256": ""},
                device_cert=peer_cert,
            ),
        )
        # Peer deletes offline pin + mixed-case synced card
        gw2 = wrap_envelope(
            peer_dev.keys,
            host_dev.pubkey_hex,
            build_envelope(
                msg_type="page/delete",
                payload={"card_id": "OFFLINEPIN02", "sha256": ""},
                device_cert=peer_cert,
            ),
        )
        gw3 = wrap_envelope(
            peer_dev.keys,
            host_dev.pubkey_hex,
            build_envelope(
                msg_type="page/delete",
                payload={"card_id": "mixedcasecard03", "sha256": ""},
                device_cert=peer_cert,
            ),
        )

        rep = process_gift_wrap_batch([gw1, gw2, gw3], home=host_home)
        assert rep.applied == 3
        assert rep.rejected == 0
        assert rep.cards_deleted == 3
        assert load_pins(home=host_home) == []
        assert outbox.list_cards(include_keys=False) == []
        assert hosted_file.is_file()  # Original file on disk never touched
        assert enc1.sha256 not in blob_store
        assert hits["delete"] == 1


# ─── 2. Peers, Local Ask, Peer Ask, Concurrency & Cancel ────────────────────


def test_peers_local_ask_concurrency_cancel_and_peer_ask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = threading.Event()
    entered = threading.Event()
    captured_local: list[dict[str, Any]] = []

    def _fake_local_ask(
        question: str,
        on_event=None,
        *,
        thinking_level: str | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[str, dict[str, object]]:
        captured_local.append({"question": question, "thinking_level": thinking_level})
        if on_event is not None:
            on_event(AskEvent(type="thinking", content="SECRET_THOUGHT_MUST_NOT_LEAK"))
            on_event(
                AskEvent(
                    type="tool_call",
                    content="read",
                    metadata={"input": {"path": "/Users/example/.syke/workspace/MEMEX.md"}},
                )
            )
            on_event(AskEvent(type="text", content="Partial answer "))
            on_event(AskEvent(type="text", content="x" * 9000))
        if "BLOCK_ME" in question:
            entered.set()
            # Wait for either gate or cancel
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if gate.is_set() or (cancel_event is not None and cancel_event.is_set()):
                    break
                time.sleep(0.02)
            if cancel_event is not None and cancel_event.is_set():
                return "Canceled.", {"canceled": True}
        return "Local Syke Answer", {"backend": "pi", "thinking_level": thinking_level}

    with _start_web(
        tmp_path,
        monkeypatch,
        local_ask_fn=_fake_local_ask,
        pair_requires_session=False,
        ask_max_parallel=1,
    ) as (srv, base, home):
        owner = load_or_create_owner_identity(home=home)
        ensure_owner_host_initialized(home=home)
        save_network_config(NetworkConfig(relay_url="http://127.0.0.1:9"), home=home)
        state = load_devices_state(home=home)
        state["this_device"]["name"] = "alpha"
        save_devices_state(state, home=home)

        peer_keys = Keys.generate()
        peer_pk = peer_keys.public_key().to_hex()
        cert = sign_device_cert(
            owner, device_pubkey_hex=peer_pk, device_name="beta", device_os="Darwin"
        )
        register_paired_peer(
            peer_pubkey=peer_pk,
            peer_name="beta",
            peer_os="Darwin",
            cert_json=cert,
            is_admin=True,
            home=home,
        )
        PeerStateDB(home=home).upsert_peer_card(
            peer_pubkey=peer_pk,
            peer_name="beta",
            os_name="Darwin",
            origin_seq=1,
            capabilities={"remote_ask": True},
            last_seen_at=int(time.time()) - 30,
        )

        # GET /api/peers
        st, _, raw = _http_call(f"{base}/api/peers")
        assert st == 200
        peers_data = json.loads(raw)
        assert peers_data["ok"] is True
        assert peers_data["this_machine"] == "alpha"
        assert peers_data["can_pair_devices"] is True
        assert len(peers_data["peers"]) == 1
        p0 = peers_data["peers"][0]
        assert p0["pubkey"] == peer_pk
        assert p0["name"] == "beta"
        assert p0["can_ask"] is True
        assert p0["is_admin"] is True
        assert p0["liveness"] == "awake"
        assert p0["last_seen_ago"].endswith("s ago")

        post_headers = {
            "Origin": base,
            "X-Syke-Local": "1",
            "X-Syke-Pair-Token": srv.web_pair_token,
            "Content-Type": "application/json",
            "Sec-Fetch-Site": "same-origin",
        }

        # Missing X-Syke-Pair-Token on POST /api/ask/start or /api/peers/ping -> 403
        st_no_tok, _, _ = _http_call(
            f"{base}/api/ask/start",
            method="POST",
            body={"target": "local", "question": "hi"},
            headers={"Origin": base, "X-Syke-Local": "1", "Content-Type": "application/json"},
        )
        assert st_no_tok == 403

        # POST /api/peers/ping
        monkeypatch.setattr(
            "syke.net.ask_remote.ping_peers_live",
            lambda **kw: [{"name": "beta", "awake": True, "rtt_ms": 14, "can_ask": True}],
        )
        st_p, _, raw_p = _http_call(
            f"{base}/api/peers/ping", method="POST", body={}, headers=post_headers
        )
        assert st_p == 200
        assert json.loads(raw_p)["peers"][0]["rtt_ms"] == 14

        # Prompt cap (>8000 chars) & invalid thinking_level rejected 400
        st_big, _, _ = _http_call(
            f"{base}/api/ask/start",
            method="POST",
            body={"target": "local", "question": "a" * 8001},
            headers=post_headers,
        )
        assert st_big == 400
        st_th, _, _ = _http_call(
            f"{base}/api/ask/start",
            method="POST",
            body={"target": "local", "question": "hi", "thinking_level": "ultra"},
            headers=post_headers,
        )
        assert st_th == 400

        # Local ask with page_context, conversation, thinking_level
        st_a, _, raw_a = _http_call(
            f"{base}/api/ask/start",
            method="POST",
            body={
                "target": "local",
                "question": "Summarize risks",
                "page_context": {"page_id": "p1", "title": "Risk Map"},
                "conversation": [{"role": "user", "text": "Earlier turn"}],
                "thinking_level": "medium",
            },
            headers=post_headers,
        )
        assert st_a == 200
        started = json.loads(raw_a)
        assert started["ok"] is True
        assert started["job_id"].startswith("l_ask_")
        assert started["target"] == "local"

        # Poll until completed
        status_body: dict[str, Any] = {}
        for _ in range(50):
            st_s, _, raw_s = _http_call(f"{base}/api/ask/status?id={started['job_id']}")
            assert st_s == 200
            status_body = json.loads(raw_s)
            if status_body["status"] != "working":
                break
            time.sleep(0.02)
        assert status_body["status"] == "completed"
        assert status_body["answer"] == "Local Syke Answer"
        assert len(status_body["partial_text"]) <= 16000
        assert "SECRET_THOUGHT_MUST_NOT_LEAK" not in status_body["partial_text"]
        assert captured_local[-1]["thinking_level"] == "medium"
        assert 'title="Risk Map"' in captured_local[-1]["question"]
        assert "Owner: Earlier turn" in captured_local[-1]["question"]

        # Bounded concurrency (max_parallel=1) + local cancel
        st_b1, _, raw_b1 = _http_call(
            f"{base}/api/ask/start",
            method="POST",
            body={"target": "local", "question": "BLOCK_ME first"},
            headers=post_headers,
        )
        assert st_b1 == 200
        jid_block = json.loads(raw_b1)["job_id"]
        assert entered.wait(timeout=2.0)

        st_b2, _, _ = _http_call(
            f"{base}/api/ask/start",
            method="POST",
            body={"target": "local", "question": "second should 429"},
            headers=post_headers,
        )
        assert st_b2 == 429

        st_c, _, raw_c = _http_call(
            f"{base}/api/ask/cancel",
            method="POST",
            body={"job_id": jid_block},
            headers=post_headers,
        )
        assert st_c == 200
        assert json.loads(raw_c)["status"] == "canceled"
        gate.set()

        # Peer ask via POST /api/ask/start -> GET /api/ask/status -> POST /api/ask/cancel
        async def _noop_drain(**_kw):
            return None

        monkeypatch.setattr("syke.net.ask_remote.drain_outbox_only", _noop_drain)
        monkeypatch.setattr("syke.net.ask_remote._can_use_host_daemon", lambda *_a, **_kw: False)
        monkeypatch.setattr("syke.daemon.ipc.poke_daemon_net", lambda *_a, **_kw: False)

        st_ra, _, raw_ra = _http_call(
            f"{base}/api/ask/start",
            method="POST",
            body={
                "target": "beta",
                "peer_pubkey": peer_pk,
                "question": "Check remote status",
                "page_context": {"page_id": "pg9", "title": "Board Deck"},
                "conversation": [{"role": "user", "text": "Prior q"}],
                "thinking_level": "low",
            },
            headers=post_headers,
        )
        assert st_ra == 200
        ra = json.loads(raw_ra)
        assert ra["ok"] is True
        assert ra["target"] == "peer"
        assert ra["target_name"] == "beta"
        assert ra["job_id"].startswith("ask_")

        # peer_pubkey disambiguates even when target is literally named "local"
        st_loc_peer, _, raw_loc_peer = _http_call(
            f"{base}/api/ask/start",
            method="POST",
            body={
                "target": "local",
                "peer_pubkey": peer_pk,
                "question": "Route via pubkey",
            },
            headers=post_headers,
        )
        assert st_loc_peer == 200
        lp = json.loads(raw_loc_peer)
        assert lp["target"] == "peer"
        assert lp["target_name"] == "beta"

        st_rs, _, raw_rs = _http_call(f"{base}/api/ask/status?id={ra['job_id']}")
        assert st_rs == 200
        assert json.loads(raw_rs)["status"] == "queued"

        st_rc, _, raw_rc = _http_call(
            f"{base}/api/ask/cancel",
            method="POST",
            body={"job_id": ra["job_id"]},
            headers=post_headers,
        )
        assert st_rc == 200
        assert json.loads(raw_rc)["status"] == "canceled"

        # Outbox must contain both the original task/request AND the task/cancel envelope
        outbox_rows = NetOutboxDB(home=home).pending_outbox()
        msg_types = []
        for row in outbox_rows:
            _spk, env = unwrap_gift_wrap(peer_keys, Event.from_json(row["event_json"]))
            msg_types.append(env["type"])
        assert "task/request" in msg_types
        assert "task/cancel" in msg_types


# ─── 3. Universal Pairing API & Non-Overridable P0-3 Rule ───────────────────


def test_universal_pair_start_targets_and_non_overridable_coadmin_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _start_web(tmp_path, monkeypatch, pair_requires_session=False) as (srv, base, home):
        ensure_owner_host_initialized(home=home)
        save_network_config(NetworkConfig(relay_url="http://127.0.0.1:9"), home=home)

        headers = {
            "Origin": base,
            "X-Syke-Local": "1",
            "X-Syke-Pair-Token": srv.web_pair_token,
            "Content-Type": "application/json",
            "Sec-Fetch-Site": "same-origin",
        }

        for target_in, expected_target, expect_qr in (
            (None, "mobile", True),
            ("mobile", "mobile", True),
            ("browser", "browser", True),
            ("syke", "syke", False),
        ):
            payload: dict[str, Any] = {
                "allow_coadmin": True,  # Attempted privilege escalation MUST be ignored
                "grant_coadmin": True,
            }
            if target_in is not None:
                payload["target"] = target_in

            st, _, raw = _http_call(
                f"{base}/api/pair/start", method="POST", body=payload, headers=headers
            )
            assert st == 200, raw
            data = json.loads(raw)
            assert data["ok"] is True
            assert data["target"] == expected_target
            assert data["expires_in_s"] == 300
            assert data["coadmin_cli_command"] == "syke peers pair"
            assert data["viewer_url"].startswith("https://")
            code = data["invite_code"]
            assert code.startswith("sp2_")
            assert f"syke peers join {code} --no-admin" == data["join_command"]
            assert f"/#pair={code}" in data["browser_pair_url"]
            assert data["host_name"] in data["agent_instruction"]
            assert f"`syke peers join {code} --no-admin`" in data["agent_instruction"]
            if expect_qr:
                assert data["qr_data_uri"].startswith("data:image/svg+xml;base64,")

            # Cryptographic proof: invite binary flag MUST have allow_coadmin=False!
            decoded = PairingInvite.decode(code)
            assert decoded.allow_coadmin is False

            # Cleanly cancel spawned session
            _http_call(
                f"{base}/api/pair/cancel",
                method="POST",
                body={"session_id": data["session_id"]},
                headers=headers,
            )

        # Invalid target -> 400
        st_bad, _, _ = _http_call(
            f"{base}/api/pair/start",
            method="POST",
            body={"target": "admin_shell"},
            headers=headers,
        )
        assert st_bad == 400


# ─── 4. Strict Loopback Security, Fetch Metadata & Linux Session Gate ───────


def test_fetch_metadata_malformed_origin_content_type_and_linux_session_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Auto-detect Linux platform without passing pair_requires_session explicitly
    monkeypatch.setattr("syke.daemon.web.sys.platform", "linux")
    with _start_web(tmp_path, monkeypatch) as (srv, base, home):
        ensure_owner_host_initialized(home=home)
        save_network_config(NetworkConfig(relay_url="http://127.0.0.1:9"), home=home)

        # Session token persisted at ~/.syke/network/web-session.token with 0600 permissions
        tok_path = web_session_token_path(home=home)
        assert tok_path.is_file()
        assert read_web_session_token(home=home) == srv.web_session_token
        if sys.platform != "win32":
            assert stat.S_IMODE(tok_path.stat().st_mode) == 0o600

        # Cross-site navigation on GET / MUST work (e.g., clicking link from view.mysyke.com)
        st_nav, _, raw_nav = _http_call(
            f"{base}/",
            headers={"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"},
        )
        assert st_nav == 200
        # On Linux (pair_requires_session=True), unauthenticated GET / MUST NOT emit pair token!
        assert srv.web_pair_token not in raw_nav.decode("utf-8")

        # Sec-Fetch-Site != same-origin or Sec-Fetch-Mode == no-cors rejected 403 on GET & POST /api/*
        for bad_hdr in (
            {"Sec-Fetch-Site": "cross-site"},
            {"Sec-Fetch-Site": "same-site"},
            {"Sec-Fetch-Site": "none"},
            {"Sec-Fetch-Mode": "no-cors"},
        ):
            st_g, _, _ = _http_call(f"{base}/api/health", headers=bad_hdr)
            assert st_g == 403, f"GET /api/health should reject {bad_hdr}"
            st_p, _, _ = _http_call(
                f"{base}/api/peers/ping",
                method="POST",
                body={},
                headers={
                    "Origin": base,
                    "X-Syke-Local": "1",
                    "Content-Type": "application/json",
                    **bad_hdr,
                },
            )
            assert st_p == 403, f"POST /api/peers/ping should reject {bad_hdr}"

        # Malformed Origin ports & non-http loopback scheme -> 403 (never 500!)
        for bad_origin in (
            "http://127.0.0.1:99999",
            "http://127.0.0.1:notaport",
            "http://[::1",
            f"https://127.0.0.1:{srv.port}",
            "null",
            f"http://user:pass@127.0.0.1:{srv.port}",
        ):
            st_o, _, _ = _http_call(
                f"{base}/api/peers/ping",
                method="POST",
                body={},
                headers={
                    "Origin": bad_origin,
                    "X-Syke-Local": "1",
                    "Content-Type": "application/json",
                },
            )
            assert st_o == 403, f"Origin {bad_origin!r} expected 403, got {st_o}"

        # Non-JSON Content-Type rejected 415 on POST /api/session
        st_ct, _, _ = _http_call(
            f"{base}/api/session",
            method="POST",
            body=b"{}",
            headers={
                "Origin": base,
                "X-Syke-Local": "1",
                "Content-Type": "text/plain",
            },
        )
        assert st_ct == 415

        # Linux session gate: GET /api/session reports unauthenticated + pair_requires_session=True
        # and does NOT leak pair_token before authentication
        st_s0, _, raw_s0 = _http_call(f"{base}/api/session")
        assert st_s0 == 200
        assert json.loads(raw_s0) == {
            "ok": True,
            "authenticated": False,
            "pair_requires_session": True,
        }

        # Public/shell endpoints stay accessible on Linux without a session cookie
        assert _http_call(f"{base}/api/health")[0] == 200
        assert _http_call(f"{base}/favicon.ico")[0] == 200
        assert _http_call(f"{base}/icon.svg")[0] == 200
        assert _http_call(f"{base}/apple-touch-icon.png")[0] == 200
        assert _http_call(f"{base}/sandbox/frame.html")[0] == 200

        # Unauthenticated masked-dir GET endpoints -> 401 with unlock_hint
        for gated_get in (
            "/api/pages",
            "/api/pages/localpage01/content",
            "/api/peers",
            "/api/ask/status?id=l_ask_deadbeef",
            "/api/log/tail",
        ):
            st_ug, _, raw_ug = _http_call(f"{base}{gated_get}")
            assert st_ug == 401, f"GET {gated_get} expected 401 on Linux, got {st_ug}"
            assert json.loads(raw_ug)["unlock_hint"] == (
                "Run syke setup web --open to unlock this local session."
            )

        # Unauthenticated POST /api/* (pair, ask/start, ask/cancel, peers/ping) -> 401 + unlock_hint
        for gated_post, payload in (
            ("/api/pair/start", {}),
            ("/api/ask/start", {"target": "local", "question": "hi"}),
            ("/api/ask/cancel", {"job_id": "l_ask_1234"}),
            ("/api/peers/ping", {}),
        ):
            st_u, _, raw_u = _http_call(
                f"{base}{gated_post}",
                method="POST",
                body=payload,
                headers={
                    "Origin": base,
                    "X-Syke-Local": "1",
                    "X-Syke-Pair-Token": srv.web_pair_token,
                    "Content-Type": "application/json",
                },
            )
            assert st_u == 401, f"POST {gated_post} expected 401 on Linux, got {st_u}"
            assert json.loads(raw_u)["unlock_hint"] == (
                "Run syke setup web --open to unlock this local session."
            )

        # Wrong token to POST /api/session -> 401
        st_bad_tok, _, _ = _http_call(
            f"{base}/api/session",
            method="POST",
            body={"token": "0" * 64},
            headers={
                "Origin": base,
                "X-Syke-Local": "1",
                "Content-Type": "application/json; charset=utf-8",
            },
        )
        assert st_bad_tok == 401

        # Valid token to POST /api/session -> sets HttpOnly SameSite=Strict cookie + returns pair_token
        st_ok_tok, hdrs_tok, raw_tok = _http_call(
            f"{base}/api/session",
            method="POST",
            body={"token": srv.web_session_token},
            headers={
                "Origin": base,
                "X-Syke-Local": "1",
                "Content-Type": "application/json; charset=utf-8",
            },
        )
        assert st_ok_tok == 200
        tok_resp = json.loads(raw_tok)
        assert tok_resp["ok"] is True
        assert tok_resp["authenticated"] is True
        assert tok_resp["pair_token"] == srv.web_pair_token
        set_cookie = hdrs_tok.get("set-cookie", "")
        assert f"syke_session={srv.web_session_token}" in set_cookie
        assert "HttpOnly" in set_cookie
        assert "SameSite=Strict" in set_cookie
        assert "Path=/" in set_cookie

        cookie_hdr = f"syke_session={srv.web_session_token}"
        # Authenticated GET /api/session hydrates pair_token (for SameSite=Strict cross-site navs)
        st_s1, _, raw_s1 = _http_call(
            f"{base}/api/session",
            headers={"Cookie": cookie_hdr, "Sec-Fetch-Site": "same-origin"},
        )
        assert st_s1 == 200
        s1_data = json.loads(raw_s1)
        assert s1_data["authenticated"] is True
        assert s1_data["pair_token"] == srv.web_pair_token

        # Authenticated GET /api/pages and /api/peers succeed; authenticated wrong Content-Type -> 415
        assert _http_call(f"{base}/api/pages", headers={"Cookie": cookie_hdr})[0] == 200
        assert _http_call(f"{base}/api/peers", headers={"Cookie": cookie_hdr})[0] == 200
        st_ct_auth, _, _ = _http_call(
            f"{base}/api/peers/ping",
            method="POST",
            body=b"{}",
            headers={
                "Origin": base,
                "X-Syke-Local": "1",
                "X-Syke-Pair-Token": srv.web_pair_token,
                "Cookie": cookie_hdr,
                "Content-Type": "text/plain",
            },
        )
        assert st_ct_auth == 415

        st_home_auth, _, raw_home_auth = _http_call(f"{base}/", headers={"Cookie": cookie_hdr})
        assert st_home_auth == 200
        assert srv.web_pair_token in raw_home_auth.decode("utf-8")

        st_pair_ok, _, raw_pair_ok = _http_call(
            f"{base}/api/pair/start",
            method="POST",
            body={"target": "syke"},
            headers={
                "Origin": base,
                "X-Syke-Local": "1",
                "X-Syke-Pair-Token": srv.web_pair_token,
                "Cookie": cookie_hdr,
                "Content-Type": "application/json",
            },
        )
        assert st_pair_ok == 200
        sid = json.loads(raw_pair_ok)["session_id"]
        _http_call(
            f"{base}/api/pair/cancel",
            method="POST",
            body={"session_id": sid},
            headers={
                "Origin": base,
                "X-Syke-Local": "1",
                "X-Syke-Pair-Token": srv.web_pair_token,
                "Cookie": cookie_hdr,
                "Content-Type": "application/json",
            },
        )


def test_cli_web_open_uses_session_token_without_printing_in_agent_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    token = "deadbeef" * 8
    tok_path = web_session_token_path(home=home)
    tok_path.parent.mkdir(parents=True, exist_ok=True)
    tok_path.write_text(token + "\n", encoding="utf-8")

    opened: list[str] = []
    monkeypatch.setattr(
        "syke.cli_commands.web.web_server_status",
        lambda port: {"ok": True, "reachable": True, "url": f"http://127.0.0.1:{port}/"},
    )
    monkeypatch.setattr("syke.cli_commands.web.webbrowser.open", lambda u: opened.append(u) or True)
    monkeypatch.setenv("SYKE_AGENT_ENV", "1")

    res = CliRunner().invoke(web_cli_cmd, ["--open"])
    assert res.exit_code == 0, res.output
    assert token not in res.output
    assert len(opened) == 1
    assert opened[0].endswith(f"/#auth={token}")


# ─── 5. thinking_level Forwarding & Daemon Wiring ───────────────────────────


def test_thinking_level_forwarded_from_ask_remote_through_sync_to_pi_ask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from syke.net.ask_remote import send_remote_peer_ask

    sender_home = tmp_path / "sender"
    receiver_home = tmp_path / "receiver"
    sender_home.mkdir()
    receiver_home.mkdir()

    # Shared owner signing both devices
    owner = load_or_create_owner_identity(home=sender_home)
    ensure_owner_host_initialized(home=sender_home)
    save_network_config(NetworkConfig(relay_url="http://127.0.0.1:9"), home=sender_home)

    recv_dev = load_or_create_device_identity(home=receiver_home, device_name="desktop-b")
    recv_cert = sign_device_cert(
        owner, device_pubkey_hex=recv_dev.pubkey_hex, device_name="desktop-b", device_os="Darwin"
    )
    register_paired_peer(
        peer_pubkey=recv_dev.pubkey_hex,
        peer_name="desktop-b",
        peer_os="Darwin",
        cert_json=recv_cert,
        home=sender_home,
    )
    save_devices_state(
        {
            "owner_pubkey": owner.pubkey_hex,
            "is_owner_host": False,
            "roster_seq": 1,
            "this_device": {
                "pubkey": recv_dev.pubkey_hex,
                "name": "desktop-b",
                "os": "Darwin",
                "role": "own_device",
                "cert_json": recv_cert,
            },
            "peers": {},
            "revoked": {},
        },
        home=receiver_home,
    )

    async def _noop_drain(**_kw):
        return None

    monkeypatch.setattr("syke.net.ask_remote.drain_outbox_only", _noop_drain)
    monkeypatch.setattr("syke.net.ask_remote._can_use_host_daemon", lambda *_a, **_kw: False)

    job = send_remote_peer_ask(
        peer_needle="desktop-b",
        question="What is the release plan?",
        user_id="tester",
        wait_s=0.0,
        ack_timeout_s=0.0,
        queue_if_asleep=True,
        home=sender_home,
        allow_ipc_fallback=False,
        page_context={"page_id": "rel1", "title": "Release Plan"},
        conversation=[{"role": "user", "text": "We talked yesterday"}],
        thinking_level="low",
    )
    assert job["status"] == "queued"

    rows = NetOutboxDB(home=sender_home).pending_outbox()
    assert len(rows) == 1
    sender_pk, raw_env = unwrap_gift_wrap(recv_dev.keys, Event.from_json(rows[0]["event_json"]))
    assert raw_env["payload"]["thinking_level"] == "low"
    assert raw_env["payload"]["page_context"]["title"] == "Release Plan"
    assert raw_env["payload"]["conversation"][0]["text"] == "We talked yesterday"

    # Execute on receiver and verify pi_ask receives thinking_level="low"
    seen_pi_kwargs: list[dict[str, Any]] = []

    class _DummyDb:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr("syke.cli_support.context.get_db", lambda _uid: _DummyDb())
    monkeypatch.setattr(
        "syke.llm.backends.pi_ask.pi_ask",
        lambda _db, _uid, q, **kw: (
            seen_pi_kwargs.append({"question": q, **kw}) or "All clear",
            {"backend": "pi"},
        ),
    )

    env = ValidatedEnvelope(
        sender_pubkey=sender_pk,
        sender_name="alpha",
        envelope_id=raw_env["id"],
        msg_type="task/request",
        wire_type="task/request",
        proto="syke.protocol.v2",
        sent_at=int(time.time()),
        ttl_s=600,
        hop_count=1,
        visited_pubkeys=(),
        payload=raw_env["payload"],
    )
    assert execute_remote_ask_job(env, home=receiver_home, user_id="tester") is True
    assert len(seen_pi_kwargs) == 1
    assert seen_pi_kwargs[0]["thinking_level"] == "low"

    # Omitted or invalid thinking_level -> None passed to pi_ask (defaults to heavy ASK_THINKING_LEVEL)
    env_default = ValidatedEnvelope(
        sender_pubkey=sender_pk,
        sender_name="alpha",
        envelope_id="env-default-thinking",
        msg_type="task/request",
        wire_type="task/request",
        proto="syke.protocol.v2",
        sent_at=int(time.time()),
        ttl_s=600,
        hop_count=1,
        visited_pubkeys=(),
        payload={"request_id": "req-def-1", "question": "Deep dive", "thinking_level": "bogus"},
    )
    assert execute_remote_ask_job(env_default, home=receiver_home, user_id="tester") is True
    assert seen_pi_kwargs[-1]["thinking_level"] is None


def test_daemon_page_save_includes_local_url_and_wires_local_ask_fn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _mock_blossom_server() as (relay_url, _store, _hits):
        home = tmp_path / "home"
        home.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
        ensure_owner_host_initialized(home=home)
        save_network_config(NetworkConfig(relay_url=relay_url), home=home)

        html_file = home / "report.html"
        html_file.write_text(
            "<!doctype html><html><head><title>Report</title></head><body>Hi</body></html>",
            encoding="utf-8",
        )
        daemon = SykeDaemon("tester")
        saved = daemon._handle_ipc_page_save({"path": str(html_file), "no_fonts": True})
        assert saved["ok"] is True
        assert saved["local_url"].startswith("http://127.0.0.1:")
        assert saved["local_url"].endswith(f"/#page={saved['id']}")

        # Verify _start_web_server wires local_ask_fn -> _handle_ipc_ask
        called: list[dict[str, Any]] = []

        def _fake_ipc_ask(
            db_path: str, q: str, on_event, *, thinking_level=None, cancel_event=None
        ):
            called.append({"db_path": db_path, "q": q, "thinking_level": thinking_level})
            return "daemon-ipc-ok", {"backend": "pi"}

        monkeypatch.setattr(daemon, "_handle_ipc_ask", _fake_ipc_ask)
        port = _free_port()
        monkeypatch.setattr("syke.config.WEB_PORT", port)
        monkeypatch.setattr("syke.config.WEB_ENABLED", True)
        daemon._start_web_server()
        assert daemon._web_server is not None
        try:
            assert daemon._web_server.local_ask_fn is not None
            ans, _meta = daemon._web_server.local_ask_fn("hello", thinking_level="high")
            assert ans == "daemon-ipc-ok"
            assert called[0]["q"] == "hello"
            assert called[0]["thinking_level"] == "high"
        finally:
            daemon._stop_web_server()


# ─── 6. Blossom Streaming Size Cap, No-Redirect & Prompt Pair Cancellation ──


def test_blossom_download_streaming_max_bytes_and_no_redirects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from syke.net.blossom import BlossomClient, BlossomError, BlossomSizeLimitError

    small_blob = b"hello world"
    small_sha = hashlib.sha256(small_blob).hexdigest()
    big_blob = b"A" * 4096
    big_sha = hashlib.sha256(big_blob).hexdigest()
    chunked_blob = b"B" * 4096
    chunked_sha = hashlib.sha256(chunked_blob).hexdigest()
    redir_sha = "c" * 64
    streamed_chunks = {"count": 0}

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            sha = self.path.removeprefix("/blob/").lstrip("/")
            if sha == small_sha:
                self.send_response(200)
                self.send_header("Content-Length", str(len(small_blob)))
                self.end_headers()
                self.wfile.write(small_blob)
                return
            if sha == big_sha:
                self.send_response(200)
                self.send_header("Content-Length", str(len(big_blob)))
                self.end_headers()
                try:
                    self.wfile.write(big_blob)
                except OSError:
                    pass
                return
            if sha == chunked_sha:
                self.send_response(200)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                try:
                    for offset in range(0, len(chunked_blob), 256):
                        part = chunked_blob[offset : offset + 256]
                        streamed_chunks["count"] += 1
                        self.wfile.write(f"{len(part):x}\r\n".encode("ascii") + part + b"\r\n")
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                except OSError:
                    pass
                return
            if sha == redir_sha:
                self.send_response(302)
                self.send_header("Location", f"/{small_sha}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        client = BlossomClient(f"http://127.0.0.1:{port}", timeout=5.0)
        assert client.download_blob(small_sha, max_bytes=1024) == small_blob

        # Content-Length exceeding max_bytes aborts upfront
        with pytest.raises(BlossomSizeLimitError):
            client.download_blob(big_sha, max_bytes=1024)

        # Chunked response without Content-Length aborts mid-stream once max_bytes exceeded
        with pytest.raises(BlossomSizeLimitError):
            client.download_blob(chunked_sha, max_bytes=1024)

        # Redirects are never followed
        with pytest.raises(BlossomError, match="302"):
            client.download_blob(redir_sha, max_bytes=1024)

        # Web endpoint translates BlossomSizeLimitError into HTTP 413
        with _start_web(tmp_path, monkeypatch, pair_requires_session=False) as (_wsrv, base, home):
            ensure_owner_host_initialized(home=home)
            relay_url = f"http://127.0.0.1:{port}"
            save_network_config(NetworkConfig(relay_url=relay_url), home=home)
            outbox = NetOutboxDB(home=home)
            outbox.upsert_card(
                {
                    "card_id": "oversized01",
                    "page_rev": 1,
                    "title": "Too Big",
                    "source_machine": "beta",
                    "source_ref": "beta://big.html",
                    "sha256": big_sha,
                    "relay_url": relay_url,
                    "key_b64url": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                    "cached": True,
                    "expires_at": int(time.time()) + 3600,
                }
            )
            monkeypatch.setattr("syke.daemon.web.MAX_PAGE_HTML_BYTES", 512)
            st_413, _, raw_413 = _http_call(f"{base}/api/pages/oversized01/content")
            assert st_413 == 413
            assert "limit" in json.loads(raw_413)["error"].lower()
    finally:
        srv.shutdown()
        srv.server_close()


def test_host_wait_and_approve_cancel_check_and_macintel_non_admin(tmp_path: Path) -> None:
    import asyncio

    from nostr_sdk import LocalRelay, uniffi_set_event_loop

    from syke.net.pairing import (
        _joiner_eligible_for_coadmin,
        create_pairing_invite,
        host_wait_and_approve,
    )

    home = tmp_path / "pair_host"
    ensure_owner_host_initialized(home=home)

    # Browser UA platform "MacIntel" MUST never qualify for co-admin
    inv_admin = create_pairing_invite(home=home, ttl_seconds=60, allow_coadmin=True)
    assert _joiner_eligible_for_coadmin(inv_admin, {"request_coadmin": True}, "MacIntel") is False
    assert _joiner_eligible_for_coadmin(inv_admin, {"request_coadmin": True}, "Darwin") is True

    # cancel_check exits promptly instead of blocking until expires_at
    async def _run() -> None:
        uniffi_set_event_loop(asyncio.get_running_loop())
        relay = LocalRelay()
        await relay.run()
        relay_ws = str(await relay.url())
        try:
            inv = create_pairing_invite(home=home, relay_ws_override=relay_ws, ttl_seconds=300)
            cancelled = False

            async def _trigger_cancel() -> None:
                nonlocal cancelled
                await asyncio.sleep(0.25)
                cancelled = True

            t0 = time.monotonic()
            task = asyncio.create_task(_trigger_cancel())
            res = await host_wait_and_approve(
                inv,
                confirm_callback=lambda _n, _o, _s: False,
                home=home,
                poll_interval_s=5.0,
                cancel_check=lambda: cancelled,
            )
            await task
            elapsed = time.monotonic() - t0
            assert res is None
            assert elapsed < 3.0, f"cancel_check took too long: {elapsed:.2f}s"
        finally:
            relay.shutdown()

    asyncio.run(_run())


def test_web_pairing_concurrent_with_live_net_runtime_zero_loop_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live SykeNetRuntime + SykeWebServer pairing + tab switch share one Nostr event loop.

    Reproduces the production UniFFI `got Future attached to a different loop` crash
    when a live daemon has SykeNetRuntime connected while the user opens Pair a device
    in the local web UI, switches tabs, and approves a joining device via SAS.
    """
    from nostr_sdk import Keys, LocalRelay

    from syke.daemon.web import _humanize_pair_error
    from syke.net.devices import register_paired_peer, sign_device_cert
    from syke.net.keys import load_or_create_owner_identity
    from syke.net.pairing import PairingInvite, joiner_request_and_finish
    from syke.net.relay_ws import run_async
    from syke.net.runtime import SykeNetRuntime

    # 0. Error hygiene: raw Python Task/coro/loop reprs must NEVER reach the UI.
    raw_exc = RuntimeError(
        "Task <Task pending name='Task-308' coro=<host_wait_and_approve() running at "
        "/Users/example/syke/net/pairing.py:237>> got Future <Future pending> attached to a different loop"
    )
    safe_msg = _humanize_pair_error(raw_exc)
    assert "Task <Task" not in safe_msg
    assert "pairing.py" not in safe_msg
    assert "different loop" not in safe_msg
    assert "Try again" in safe_msg

    # 1. Start a live in-process LocalRelay on the shared Nostr loop.
    async def _start_relay() -> tuple[LocalRelay, str]:
        relay = LocalRelay()
        await relay.run()
        return relay, str(await relay.url())

    relay, relay_ws = run_async(_start_relay())
    relay_http = relay_ws.replace("ws://", "http://")

    rt: SykeNetRuntime | None = None
    try:
        with _start_web(tmp_path, monkeypatch, pair_requires_session=False) as (
            srv,
            base,
            home_host,
        ):
            # Initialize host with one already-paired peer so SykeNetRuntime goes ACTIVE & CONNECTED
            ensure_owner_host_initialized(home=home_host)
            owner = load_or_create_owner_identity(home=home_host)
            dummy_peer = Keys.generate().public_key().to_hex()
            dummy_cert = sign_device_cert(
                owner,
                device_pubkey_hex=dummy_peer,
                device_name="existing-peer",
                device_os="Darwin",
            )
            register_paired_peer(
                peer_pubkey=dummy_peer,
                peer_name="existing-peer",
                peer_os="Darwin",
                cert_json=dummy_cert,
                is_admin=False,
                home=home_host,
            )
            save_network_config(NetworkConfig(relay_url=relay_http), home=home_host)

            rt = SykeNetRuntime(
                user_id="tester",
                home=home_host,
                relay_urls_override=[relay_ws],
            )
            rt.start()
            # Wait for SykeNetRuntime to connect its persistent push WebSocket
            connect_deadline = time.monotonic() + 8.0
            while time.monotonic() < connect_deadline:
                if rt.status().get("connected"):
                    break
                time.sleep(0.05)
            assert rt.status().get("connected") is True, rt.status()

            headers = {
                "Origin": base,
                "Content-Type": "application/json",
                "X-Syke-Local": "1",
                "X-Syke-Pair-Token": srv.web_pair_token,
            }

            # 2. Open modal on 'syke' tab, then immediately switch to 'browser' tab (exercises teardown)
            st1, _, raw1 = _http_call(
                f"{base}/api/pair/start",
                method="POST",
                body={"target": "syke"},
                headers=headers,
            )
            assert st1 == 200, raw1
            time.sleep(0.15)

            st2, _, raw2 = _http_call(
                f"{base}/api/pair/start",
                method="POST",
                body={"target": "browser"},
                headers=headers,
            )
            assert st2 == 200, raw2
            d2 = json.loads(raw2)
            sid = d2["session_id"]
            invite = PairingInvite.decode(d2["invite_code"])
            assert invite.allow_coadmin is False

            # 3. Run real joiner concurrently against the live relay on the SAME process!
            home_joiner = tmp_path / "pair_joiner"
            home_joiner.mkdir()
            joiner_sas: list[str] = []
            joiner_result: dict[str, Any] = {}
            joiner_errors: list[BaseException] = []

            def _joiner_worker() -> None:
                try:
                    res = run_async(
                        joiner_request_and_finish(
                            invite,
                            confirm_callback=lambda _host, sas: joiner_sas.append(sas) or True,
                            home=home_joiner,
                            device_name="Split Browser",
                            poll_interval_s=0.15,
                            request_coadmin=False,
                        )
                    )
                    joiner_result.update(res)
                except BaseException as exc:
                    joiner_errors.append(exc)

            jt = threading.Thread(target=_joiner_worker, daemon=True)
            jt.start()

            # 4. Poll /api/pair/status until host enters 'confirm' with matching 6-digit SAS
            confirm_snap: dict[str, Any] | None = None
            confirm_deadline = time.monotonic() + 10.0
            while time.monotonic() < confirm_deadline:
                st_p, _, raw_p = _http_call(f"{base}/api/pair/status?id={sid}")
                assert st_p == 200, raw_p
                snap = json.loads(raw_p)
                assert snap["state"] != "error", f"Pairing crashed: {snap}"
                if snap["state"] == "confirm":
                    confirm_snap = snap
                    break
                time.sleep(0.1)

            assert confirm_snap is not None, "Host never reached SAS confirm state"
            assert joiner_sas, "Joiner never computed SAS"
            assert confirm_snap["safety_code"] == joiner_sas[0]
            assert confirm_snap["device_name"] == "Split Browser"

            # 5. Approve via HTTP -> completes SAS handshake cleanly, strictly non-admin
            st_dec, _, raw_dec = _http_call(
                f"{base}/api/pair/decision",
                method="POST",
                body={"session_id": sid, "approve": True},
                headers=headers,
            )
            assert st_dec == 200, raw_dec

            paired_snap: dict[str, Any] | None = None
            pair_deadline = time.monotonic() + 10.0
            while time.monotonic() < pair_deadline:
                st_p, _, raw_p = _http_call(f"{base}/api/pair/status?id={sid}")
                assert st_p == 200, raw_p
                snap = json.loads(raw_p)
                assert snap["state"] != "error", f"Pairing approval failed: {snap}"
                if snap["state"] == "paired":
                    paired_snap = snap
                    break
                time.sleep(0.1)

            jt.join(timeout=8.0)
            assert not joiner_errors, f"Joiner failed: {joiner_errors}"
            assert paired_snap is not None
            assert paired_snap["safety_code"] == joiner_sas[0]
            assert joiner_result.get("safety_code") == joiner_sas[0]
            assert joiner_result.get("is_admin") is False

            # 6. Prove SykeNetRuntime stayed healthy throughout with ZERO loop errors!
            rt_status = rt.status()
            assert rt_status.get("connected") is True, rt_status
            assert rt_status.get("reconnects") == 0, rt_status
            assert rt_status.get("last_error") is None, rt_status
    finally:
        if rt is not None:
            rt.stop()
        relay.shutdown()
