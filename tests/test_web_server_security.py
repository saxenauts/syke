"""Consolidated security & real-invariant tests for loopback SykeWebServer."""

from __future__ import annotations

import hashlib
import http.client
import http.server
import json
import logging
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
from nostr_sdk import Event, Keys, LocalRelay

from syke.daemon.web import (
    SykeWebServer,
    _PageHtmlCache,
    read_web_session_token,
    web_session_token_path,
)
from syke.llm.backends import AskEvent
from syke.net.blossom import BlossomClient, BlossomError, BlossomSizeLimitError
from syke.net.crypto import encrypt_html_blob
from syke.net.devices import (
    ensure_owner_host_initialized,
    load_devices_state,
    register_paired_peer,
    save_devices_state,
    sign_device_cert,
)
from syke.net.keys import NetworkConfig, load_or_create_owner_identity, save_network_config
from syke.net.outbox import NetOutboxDB
from syke.net.pairing import PairingInvite, joiner_request_and_finish
from syke.net.protocol import unwrap_gift_wrap
from syke.net.relay_ws import run_async
from syke.net.runtime import SykeNetRuntime
from syke.pages.store import load_pins, upsert_pin
from syke.runtime.threads import ThreadManager, WebEventBus
from syke.runtime.workers import WorkerManager, WorkerRecord
from syke.spaces import add_space


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _http(
    url: str,
    *,
    method: str = "GET",
    body: dict[str, Any] | bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    data = json.dumps(body).encode("utf-8") if isinstance(body, dict) else body
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as err:
        return (
            err.code,
            ({k.lower(): v for k, v in err.headers.items()} if err.headers else {}),
            err.read(),
        )


def _hdrs(base: str, tok: str, **extra: str) -> dict[str, str]:
    return {
        "Origin": base,
        "Content-Type": "application/json",
        "X-Syke-Local": "1",
        "X-Syke-Pair-Token": tok,
        "Sec-Fetch-Site": "same-origin",
        **extra,
    }


def _read_sse(
    resp: http.client.HTTPResponse, *, count: int | None = None, until: str | None = None
) -> list[dict[str, Any]]:
    out, cid, ctype, cdata = [], "", "message", []
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        raw = resp.fp.readline()
        if not raw:
            break
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        if line == "":
            if cdata:
                txt = "\n".join(cdata)
                try:
                    parsed: Any = json.loads(txt)
                except json.JSONDecodeError:
                    parsed = txt
                out.append({"id": cid, "event": ctype, "data": parsed})
                if (until and ctype == until) or (count and len(out) >= count):
                    break
            cid, ctype, cdata = "", "message", []
        elif line.startswith("id:"):
            cid = line[3:].strip()
        elif line.startswith("event:"):
            ctype = line[6:].strip()
        elif line.startswith("data:"):
            cdata.append(line[5:].lstrip())
    return out


def _pin(pid: str, src: Path, sha: str, relay: str, key: str, **kw: Any) -> dict[str, Any]:
    now = int(time.time())
    return {
        "id": pid,
        "page_rev": 1,
        "title": pid,
        "source_path": str(src),
        "source_machine": "alpha",
        "sha256": sha,
        "relay_url": relay,
        "inlined_external_fonts": 0,
        "updated_at": now,
        "expires_at": now + 3600,
        "key_b64url": key,
        **kw,
    }


def _card(cid: str, sha: str, relay: str, key: str, **kw: Any) -> dict[str, Any]:
    return {
        "card_id": cid,
        "page_rev": 1,
        "title": cid,
        "source_machine": "beta",
        "source_ref": f"beta://{cid}.html",
        "sha256": sha,
        "relay_url": relay,
        "key_b64url": key,
        "cached": True,
        "expires_at": int(time.time()) + 3600,
        **kw,
    }


@contextmanager
def _start_web(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    local_ask_fn=None,
    tm: ThreadManager | None = None,
    wm: WorkerManager | None = None,
    pair_requires_session: bool | None = False,
):
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    html = tmp_path / "index.html"
    html.write_text("<!doctype html><html><head></head><body>ok</body></html>", encoding="utf-8")
    port = _free_port()
    srv = SykeWebServer(
        "tester",
        port,
        html,
        local_ask_fn=local_ask_fn,
        thread_manager=tm,
        worker_manager=wm,
        pair_requires_session=pair_requires_session,
    )
    assert srv.start() is True
    try:
        yield srv, f"http://127.0.0.1:{port}", port, home
    finally:
        srv.stop()


@contextmanager
def _loopback_blossom():
    store: dict[str, bytes] = {}
    hits, chunked, redirs = {"get": 0, "delete": 0}, set(), {}

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            hits["get"] += 1
            sha = self.path.removeprefix("/blob/").lstrip("/")
            if sha in redirs:
                self.send_response(302)
                self.send_header("Location", redirs[sha])
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            blob = store.get(sha)
            if blob is None:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if sha in chunked:
                self.send_response(200)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                try:
                    for off in range(0, len(blob), 256):
                        part = blob[off : off + 256]
                        self.wfile.write(f"{len(part):x}\r\n".encode("ascii") + part + b"\r\n")
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                except OSError:
                    pass
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(blob)))
            self.end_headers()
            try:
                self.wfile.write(blob)
            except OSError:
                pass

        def do_DELETE(self) -> None:  # noqa: N802
            hits["delete"] += 1
            store.pop(self.path.removeprefix("/blob/").lstrip("/"), None)
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}", store, hits, chunked, redirs
    finally:
        srv.shutdown()
        srv.server_close()


def test_origin_fetch_metadata_malformed_origin_415_and_linux_session_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("syke.daemon.web.sys.platform", "linux")
    with _start_web(tmp_path, monkeypatch, pair_requires_session=None) as (srv, base, port, home):
        ensure_owner_host_initialized(home=home)
        save_network_config(NetworkConfig(relay_url="http://127.0.0.1:9"), home=home)

        tok_path = web_session_token_path(home=home)
        assert tok_path.is_file() and read_web_session_token(home=home) == srv.web_session_token
        if sys.platform != "win32":
            assert stat.S_IMODE(tok_path.stat().st_mode) == 0o600

        st_nav, _, raw_nav = _http(
            f"{base}/", headers={"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"}
        )
        assert st_nav == 200 and srv.web_pair_token not in raw_nav.decode("utf-8")

        base_post = {"Origin": base, "X-Syke-Local": "1", "Content-Type": "application/json"}
        for bad in (
            {"Sec-Fetch-Site": "cross-site"},
            {"Sec-Fetch-Site": "same-site"},
            {"Sec-Fetch-Site": "none"},
            {"Sec-Fetch-Mode": "no-cors"},
        ):
            assert _http(f"{base}/api/health", headers=bad)[0] == 403
            assert (
                _http(
                    f"{base}/api/peers/ping", method="POST", body={}, headers={**base_post, **bad}
                )[0]
                == 403
            )

        for bad_org in (
            "http://127.0.0.1:99999",
            "http://127.0.0.1:bad",
            "http://[::1",
            f"https://127.0.0.1:{srv.port}",
            "null",
            f"http://u:p@127.0.0.1:{srv.port}",
        ):
            assert (
                _http(
                    f"{base}/api/peers/ping",
                    method="POST",
                    body={},
                    headers={**base_post, "Origin": bad_org},
                )[0]
                == 403
            )

        assert (
            _http(
                f"{base}/api/session",
                method="POST",
                body=b"{}",
                headers={**base_post, "Content-Type": "text/plain"},
            )[0]
            == 415
        )
        assert (
            _http(f"{base}/api/health")[0] == 200 and _http(f"{base}/sandbox/frame.html")[0] == 200
        )

        for path in ("/api/pages", "/api/peers", "/api/threads", "/api/events", "/api/log/tail"):
            st, _, raw = _http(f"{base}{path}")
            assert st == 401 and "syke setup web --open" in json.loads(raw)["unlock_hint"]
        for path in (
            "/api/pair/start",
            "/api/peers/ping",
            "/api/threads",
            "/api/pages/abc123/delete",
        ):
            st, _, raw = _http(
                f"{base}{path}", method="POST", body={}, headers=_hdrs(base, srv.web_pair_token)
            )
            assert st == 401 and "syke setup web --open" in json.loads(raw)["unlock_hint"]

        assert (
            _http(
                f"{base}/api/session", method="POST", body={"token": "0" * 64}, headers=base_post
            )[0]
            == 401
        )
        st_ok, h_ok, raw_ok = _http(
            f"{base}/api/session",
            method="POST",
            body={"token": srv.web_session_token},
            headers=base_post,
        )
        assert st_ok == 200 and json.loads(raw_ok)["pair_token"] == srv.web_pair_token
        sc = h_ok.get("set-cookie", "")
        assert (
            f"syke_session={srv.web_session_token}" in sc
            and "HttpOnly" in sc
            and "SameSite=Strict" in sc
        )

        cookie = f"syke_session={srv.web_session_token}"
        assert _http(f"{base}/api/pages", headers={"Cookie": cookie})[0] == 200
        assert _http(f"{base}/api/threads", headers={"Cookie": cookie})[0] == 200
        assert (
            _http(
                f"{base}/api/peers/ping",
                method="POST",
                body=b"{}",
                headers={
                    **_hdrs(base, srv.web_pair_token, Cookie=cookie),
                    "Content-Type": "text/plain",
                },
            )[0]
            == 415
        )

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
        conn.request(
            "GET", "/api/events", headers={"Cookie": cookie, "Sec-Fetch-Site": "same-origin"}
        )
        resp = conn.getresponse()
        assert resp.status == 200 and "text/event-stream" in (resp.getheader("Content-Type") or "")
        conn.close()


def test_pages_api_blossom_decrypt_ssrf_413_local_only_and_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _loopback_blossom() as (relay, store, hits, chunked, redirs):
        with _start_web(tmp_path, monkeypatch) as (_srv, base, _port, home):
            ensure_owner_host_initialized(home=home)
            save_network_config(NetworkConfig(relay_url=relay), home=home)
            state = load_devices_state(home=home)
            state["this_device"]["name"] = "alpha"
            save_devices_state(state, home=home)

            local_html = home / "notes.html"
            local_html.write_text(
                "<!doctype html><html><body>Offline Fast Path</body></html>", encoding="utf-8"
            )
            loc_enc = encrypt_html_blob(
                "<html><body>Fallback</body></html>", title="Local", source_ref="a://n"
            )
            rem_enc = encrypt_html_blob(
                "<!doctype html><html><body>Decrypted Server-Side</body></html>",
                title="Rem",
                source_ref="b://m",
            )
            store[loc_enc.sha256], store[rem_enc.sha256] = loc_enc.ciphertext, rem_enc.ciphertext
            upsert_pin(
                _pin(
                    "localpage01", local_html, loc_enc.sha256, relay, loc_enc.key_b64url, page_rev=2
                ),
                home=home,
            )
            outbox = NetOutboxDB(home=home)
            outbox.upsert_card(
                _card("remotepage1", rem_enc.sha256, relay, rem_enc.key_b64url, page_rev=3)
            )
            outbox.upsert_card(
                _card("ssrfpage01", rem_enc.sha256, "http://169.254.169.254", rem_enc.key_b64url)
            )

            st, hdrs, raw = _http(f"{base}/api/pages")
            assert st == 200 and "frame-src 'self'" in hdrs["content-security-policy"]
            assert hdrs["cross-origin-opener-policy"] == "same-origin"
            assert "key_b64url" not in raw.decode() and rem_enc.key_b64url not in raw.decode()

            st_l, h_l, raw_l = _http(f"{base}/api/pages/LOCALPAGE01/content")
            assert st_l == 200 and h_l["x-content-type-options"] == "nosniff"
            assert "Offline Fast Path" in json.loads(raw_l)["html"] and hits["get"] == 0

            st_r, _, raw_r = _http(f"{base}/api/pages/{rem_enc.sha256[:10].upper()}/content")
            assert (
                st_r == 200
                and "Decrypted Server-Side" in json.loads(raw_r)["html"]
                and hits["get"] == 1
            )
            assert _http(f"{base}/api/pages/remotepage1/content")[0] == 200 and hits["get"] == 1
            assert _http(f"{base}/api/pages/ssrfpage01/content")[0] == 403
            assert _http(f"{base}/api/pages/bad!/content")[0] == 400

            # Streaming max_bytes (Content-Length & chunked), no 302 redirect & web 413
            big, ch = b"A" * 4096, b"B" * 4096
            big_sha, ch_sha, redir_sha = (
                hashlib.sha256(big).hexdigest(),
                hashlib.sha256(ch).hexdigest(),
                "c" * 64,
            )
            store[big_sha], store[ch_sha] = big, ch
            chunked.add(ch_sha)
            redirs[redir_sha] = f"/{loc_enc.sha256}"
            client = BlossomClient(relay, timeout=5.0)
            with pytest.raises(BlossomSizeLimitError):
                client.download_blob(big_sha, max_bytes=1024)
            with pytest.raises(BlossomSizeLimitError):
                client.download_blob(ch_sha, max_bytes=1024)
            with pytest.raises(BlossomError, match="302"):
                client.download_blob(redir_sha, max_bytes=1024)

            outbox.upsert_card(_card("oversized01", big_sha, relay, "A" * 43))
            monkeypatch.setattr("syke.daemon.web.MAX_PAGE_HTML_BYTES", 512)
            assert _http(f"{base}/api/pages/oversized01/content")[0] == 413

            # Sealed /sandbox/frame.html CSP + CORP + nosniff
            st_sb, h_sb, raw_sb = _http(f"{base}/sandbox/frame.html?r=1&n=abc")
            assert st_sb == 200 and h_sb["cross-origin-resource-policy"] == "same-origin"
            assert "default-src 'none'" in h_sb["content-security-policy"]
            assert (
                "connect-src 'none'" in h_sb["content-security-policy"]
                and "syke-render" in raw_sb.decode()
            )

            # local_only page renders without Blossom; missing file -> 404
            lp_dir = home / ".syke" / "network" / "local_pages"
            lp_dir.mkdir(parents=True, exist_ok=True)
            lp = lp_dir / "workpage01.html"
            lp.write_text(
                "<!doctype html><html><body>Confidential Local</body></html>", encoding="utf-8"
            )
            upsert_pin(
                _pin(
                    "workpage01",
                    home / "gone.html",
                    "",
                    "",
                    "",
                    local_html_path=str(lp),
                    local_only=True,
                ),
                home=home,
            )
            assert (
                "Confidential Local"
                in json.loads(_http(f"{base}/api/pages/workpage01/content")[2])["html"]
            )
            lp.unlink()
            assert _http(f"{base}/api/pages/workpage01/content")[0] == 404

    cache = _PageHtmlCache(max_entries=2, max_bytes=10)
    cache.put(("a", 1), "12345", 5)
    cache.put(("b", 1), "67890", 5)
    assert cache.get(("a", 1)) == "12345"
    cache.put(("c", 1), "12345", 5)
    assert cache.get(("b", 1)) is None and cache.evict_sha256("A") == 1


def test_page_delete_cleans_stores_blob_queues_e2ee_preserves_disk_and_enforces_csrf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("syke.daemon.ipc.poke_daemon_net", lambda _uid, **_kw: True)
    with _loopback_blossom() as (relay, store, hits, _c, _r):
        with _start_web(tmp_path, monkeypatch) as (srv, base, _port, home):
            owner = load_or_create_owner_identity(home=home)
            ensure_owner_host_initialized(home=home)
            save_network_config(NetworkConfig(relay_url=relay), home=home)
            peer_keys = Keys.generate()
            peer_pk = peer_keys.public_key().to_hex()
            cert = sign_device_cert(
                owner, device_pubkey_hex=peer_pk, device_name="phone", device_os="iOS"
            )
            register_paired_peer(
                peer_pubkey=peer_pk, peer_name="phone", peer_os="iOS", cert_json=cert, home=home
            )

            src = home / "keep_me.html"
            orig = "<!doctype html><html><body>Original File</body></html>"
            src.write_text(orig, encoding="utf-8")
            enc = encrypt_html_blob(orig, title="Keep", source_ref="host://keep_me.html")
            store[enc.sha256] = enc.ciphertext
            upsert_pin(_pin("LocalDel01", src, enc.sha256, relay, enc.key_b64url), home=home)
            outbox = NetOutboxDB(home=home)
            outbox.upsert_card(_card("LocalDel01", enc.sha256, relay, enc.key_b64url))
            assert _http(f"{base}/api/pages/LocalDel01/content")[0] == 200

            hdrs = _hdrs(base, srv.web_pair_token)
            url = f"{base}/api/pages/LocalDel01/delete"
            assert (
                _http(
                    url, method="POST", body={}, headers={**hdrs, "Sec-Fetch-Site": "cross-site"}
                )[0]
                == 403
            )
            assert (
                _http(
                    url,
                    method="POST",
                    body={},
                    headers={k: v for k, v in hdrs.items() if k != "X-Syke-Pair-Token"},
                )[0]
                == 403
            )
            assert (
                _http(
                    url, method="POST", body=b"{}", headers={**hdrs, "Content-Type": "text/plain"}
                )[0]
                == 415
            )

            st_del, _, raw_del = _http(
                f"{base}/api/pages/localdel01/delete", method="POST", body={}, headers=hdrs
            )
            assert st_del == 200 and json.loads(raw_del)["remote_deleted"] is True
            assert src.read_text(encoding="utf-8") == orig and load_pins(home=home) == []
            assert (
                outbox.list_cards(include_keys=False) == []
                and enc.sha256 not in store
                and hits["delete"] == 1
            )
            assert _http(f"{base}/api/pages/LocalDel01/content")[0] == 404

            rows = outbox.pending_outbox()
            assert len(rows) == 1
            _spk, env = unwrap_gift_wrap(peer_keys, Event.from_json(rows[0]["event_json"]))
            assert env["type"] == "page/delete" and env["payload"]["card_id"] == "LocalDel01"


def test_universal_pair_start_non_overridable_coadmin_and_concurrent_sas_no_loop_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _start_relay() -> tuple[LocalRelay, str]:
        relay = LocalRelay()
        await relay.run()
        return relay, str(await relay.url())

    relay, relay_ws = run_async(_start_relay())
    rt: SykeNetRuntime | None = None
    try:
        with _start_web(tmp_path, monkeypatch) as (srv, base, _port, home):
            ensure_owner_host_initialized(home=home)
            owner = load_or_create_owner_identity(home=home)
            p0 = Keys.generate().public_key().to_hex()
            cert0 = sign_device_cert(
                owner, device_pubkey_hex=p0, device_name="peer0", device_os="Darwin"
            )
            register_paired_peer(
                peer_pubkey=p0, peer_name="peer0", peer_os="Darwin", cert_json=cert0, home=home
            )
            save_network_config(
                NetworkConfig(relay_url=relay_ws.replace("ws://", "http://")), home=home
            )

            rt = SykeNetRuntime(user_id="tester", home=home, relay_urls_override=[relay_ws])
            rt.start()
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline and not rt.status().get("connected"):
                time.sleep(0.05)
            assert rt.status().get("connected") is True

            hdrs = _hdrs(base, srv.web_pair_token)
            assert (
                _http(
                    f"{base}/api/pair/start", method="POST", body={"target": "admin"}, headers=hdrs
                )[0]
                == 400
            )
            for tgt in (None, "mobile", "syke"):
                body = {
                    "allow_coadmin": True,
                    "grant_coadmin": True,
                    **({"target": tgt} if tgt else {}),
                }
                st, _, raw = _http(f"{base}/api/pair/start", method="POST", body=body, headers=hdrs)
                assert st == 200
                data = json.loads(raw)
                assert PairingInvite.decode(data["invite_code"]).allow_coadmin is False
                _http(
                    f"{base}/api/pair/cancel",
                    method="POST",
                    body={"session_id": data["session_id"]},
                    headers=hdrs,
                )

            # Live concurrent SAS pairing (tab switch syke -> browser) while SykeNetRuntime is connected
            assert (
                _http(
                    f"{base}/api/pair/start", method="POST", body={"target": "syke"}, headers=hdrs
                )[0]
                == 200
            )
            st2, _, raw2 = _http(
                f"{base}/api/pair/start", method="POST", body={"target": "browser"}, headers=hdrs
            )
            assert st2 == 200
            d2 = json.loads(raw2)
            sid, invite = d2["session_id"], PairingInvite.decode(d2["invite_code"])
            assert invite.allow_coadmin is False

            j_home, j_sas, j_res, j_err = tmp_path / "joiner", [], {}, []
            j_home.mkdir()

            def _join() -> None:
                try:
                    j_res.update(
                        run_async(
                            joiner_request_and_finish(
                                invite,
                                confirm_callback=lambda _h, sas: j_sas.append(sas) or True,
                                home=j_home,
                                device_name="Split Browser",
                                poll_interval_s=0.15,
                                request_coadmin=False,
                            )
                        )
                    )
                except BaseException as exc:
                    j_err.append(exc)

            jt = threading.Thread(target=_join, daemon=True)
            jt.start()

            def _wait_state(want: str) -> dict[str, Any]:
                dl = time.monotonic() + 10.0
                while time.monotonic() < dl:
                    snap = json.loads(_http(f"{base}/api/pair/status?id={sid}")[2])
                    assert snap["state"] != "error", snap
                    if snap["state"] == want:
                        return snap
                    time.sleep(0.1)
                raise AssertionError(f"Timed out waiting for {want}")

            confirm = _wait_state("confirm")
            assert j_sas and confirm["safety_code"] == j_sas[0]
            assert (
                _http(
                    f"{base}/api/pair/decision",
                    method="POST",
                    body={"session_id": sid, "approve": True},
                    headers=hdrs,
                )[0]
                == 200
            )
            _wait_state("paired")
            jt.join(timeout=8.0)
            assert not j_err and j_res.get("is_admin") is False
            assert (
                rt.status().get("connected")
                and rt.status().get("reconnects") == 0
                and rt.status().get("last_error") is None
            )
    finally:
        if rt is not None:
            rt.stop()
        relay.shutdown()


def test_persistent_threads_crud_spaces_sse_no_cot_steer_stop_and_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate, started, aborted = threading.Event(), threading.Event(), threading.Event()
    steers, calls = [], 0

    class _FakeRt:
        is_alive = True
        steer = staticmethod(lambda msg, **_kw: (steers.append(msg), {"ok": True})[1])
        abort = staticmethod(lambda: aborted.set())

    def _ask(q: str, *, on_event=None, on_runtime_ready=None, cancel_event=None, **_kw):
        nonlocal calls
        calls += 1
        if on_event:
            on_event(AskEvent(type="thinking", content="SECRET_COT"))
            on_event(AskEvent(type="text", content="Hello "))
            on_event(AskEvent(type="text", content="world!"))
        if q == "HOLD":
            if on_runtime_ready:
                on_runtime_ready(_FakeRt())
            started.set()
            if cancel_event and cancel_event.wait(4.0):
                return "Canceled.", {"backend": "pi", "canceled": True}
            gate.wait(4.0)
        return "Hello world!", {"backend": "pi", "session_file": "/tmp/persisted.jsonl"}

    wm = WorkerManager(user_id="tester")
    with _start_web(tmp_path, monkeypatch, local_ask_fn=_ask, wm=wm) as (srv, base, port, home):
        add_space("work", [str(home / "work")], name="Work", local_only=True, home=home)
        hdrs = _hdrs(base, srv.web_pair_token)
        tid = json.loads(
            _http(f"{base}/api/threads", method="POST", body={"space_id": "work"}, headers=hdrs)[2]
        )["thread"]["id"]

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
        conn.request("GET", "/api/events", headers={"Sec-Fetch-Site": "same-origin"})
        resp = conn.getresponse()
        try:
            assert (
                _http(
                    f"{base}/api/threads/{tid}/message",
                    method="POST",
                    body={"text": "Hi"},
                    headers=hdrs,
                )[0]
                == 202
            )
            evs = _read_sse(resp, until="turn_done")
            assert all("SECRET_COT" not in json.dumps(e) for e in evs)
            assert (
                "".join(e["data"]["delta"] for e in evs if e["event"] == "turn_delta")
                == "Hello world!"
            )
        finally:
            conn.close()

        listed = json.loads(_http(f"{base}/api/threads")[2])
        assert any(t["id"] == tid for t in listed["threads"]) and {
            s["id"] for s in listed["spaces"]
        } == {"work"}

        tid2 = json.loads(_http(f"{base}/api/threads", method="POST", body={}, headers=hdrs)[2])[
            "thread"
        ]["id"]
        wrk = WorkerRecord("w1", tid2, "peer", "Ask", "t", status="running")
        wm._workers["w1"] = wrk
        assert (
            _http(
                f"{base}/api/threads/{tid2}/message",
                method="POST",
                body={"text": "HOLD"},
                headers=hdrs,
            )[0]
            == 202
        )
        assert started.wait(3.0)
        assert (
            json.loads(
                _http(
                    f"{base}/api/threads/{tid2}/message",
                    method="POST",
                    body={"text": "Focus", "mode": "steer"},
                    headers=hdrs,
                )[2]
            )["steered"]
            is True
        )
        assert steers == ["Focus"]
        assert (
            json.loads(
                _http(f"{base}/api/threads/{tid2}/stop", method="POST", body={}, headers=hdrs)[2]
            )["canceled_workers"]
            == 1
        )
        assert aborted.is_set() and wrk.status == "canceled"

        assert (
            _http(
                f"{base}/api/threads/{tid2}",
                method="DELETE",
                headers={"Origin": base, "X-Syke-Local": "1"},
            )[0]
            == 403
        )
        del_hdrs = {k: v for k, v in hdrs.items() if k != "Content-Type"}
        assert _http(f"{base}/api/threads/{tid2}", method="DELETE", headers=del_hdrs)[0] == 200
        assert calls == 2

    with _start_web(tmp_path, monkeypatch, local_ask_fn=_ask) as (_srv2, base2, _p2, _h2):
        detail = json.loads(_http(f"{base2}/api/threads/{tid}")[2])
        assert detail["thread"]["session_file"] == "/tmp/persisted.jsonl"
        assert [m["text"] for m in detail["messages"]] == ["Hi", "Hello world!"]


def test_sse_last_event_id_replay_503_overflow_and_fast_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bus = WebEventBus(max_clients=2)
    tm = ThreadManager(tmp_path / "threads.sqlite", event_bus=bus)
    with _start_web(tmp_path, monkeypatch, tm=tm) as (srv, base, port, _home):
        id1 = bus.publish("turn_delta", {"thread_id": "t1", "delta": "A"})
        id2 = bus.publish("turn_delta", {"thread_id": "t1", "delta": "B"})
        id3 = bus.publish("turn_done", {"thread_id": "t1", "status": "completed"})

        c1 = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
        c1.request(
            "GET",
            "/api/events",
            headers={"Last-Event-ID": str(id1), "Sec-Fetch-Site": "same-origin"},
        )
        r1 = c1.getresponse()
        assert [int(e["id"]) for e in _read_sse(r1, count=2)] == [id2, id3]

        c2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
        c2.request(
            "GET", f"/api/events?last_event_id={id2}", headers={"Sec-Fetch-Site": "same-origin"}
        )
        r2 = c2.getresponse()
        assert [int(e["id"]) for e in _read_sse(r2, count=1)] == [id3]

        assert bus.client_count == 2 and _http(f"{base}/api/events")[0] == 503
        t0 = time.monotonic()
        srv.stop()
        assert (time.monotonic() - t0) * 1000.0 < 200.0
        assert r1.fp.readline() == b"" and r2.fp.readline() == b""
        c1.close()
        c2.close()


def test_runtime_proposal_post_guards_and_secret_redaction_in_response_and_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    tm = ThreadManager(tmp_path / "threads.sqlite")
    tm.create_thread(thread_id="thr_1", title="Runtime")
    tm.create_proposal("thr_1", "switch_model", "Switch", {"provider": "openai", "model": "gpt-5"})
    secret, invoked = "sk-live-secret-never-log-998877", []

    with _start_web(tmp_path, monkeypatch, tm=tm) as (srv, base, _port, _home):
        hdrs = _hdrs(base, srv.web_pair_token)
        for sfx, body in (("approve", {}), ("reject", {}), ("oauth-input", {"value": "x"})):
            assert (
                _http(
                    f"{base}/api/runtime/proposals/p1/{sfx}", method="POST", body=body, headers=hdrs
                )[0]
                == 503
            )

        def _approve(pid: str, *, api_key: str = "", oauth_code: str = "") -> Any:
            invoked.append(f"approve:{pid}")
            if pid == "prop_boom":
                raise RuntimeError(f"upstream failed with {api_key}")
            if pid == "prop_valerr":
                raise ValueError(f"invalid key {api_key}")
            return 200, {"ok": True, "proposal": {"id": pid, "status": "applying"}}

        srv.set_runtime_control_handlers(
            approve=_approve,
            reject=lambda pid: (
                invoked.append(f"reject:{pid}"),
                {"ok": True, "proposal": {"id": pid, "status": "rejected"}},
            )[1],
            oauth_input=lambda pid, _v: (
                invoked.append(f"oauth:{pid}"),
                {"ok": True, "proposal": {"id": pid, "status": "applying"}},
            )[1],
        )

        for ep, body in (
            ("/api/runtime/proposals/p1/approve", {}),
            ("/api/runtime/proposals/p1/reject", {}),
            ("/api/runtime/proposals/p1/oauth-input", {"value": "xyz"}),
        ):
            for bad_h in (
                {**hdrs, "Origin": "https://evil.example"},
                {k: v for k, v in hdrs.items() if k != "Origin"},
                {**hdrs, "Sec-Fetch-Site": "cross-site"},
                {k: v for k, v in hdrs.items() if k != "X-Syke-Local"},
                {**hdrs, "X-Syke-Pair-Token": "wrong"},
            ):
                assert _http(f"{base}{ep}", method="POST", body=body, headers=bad_h)[0] == 403
            assert (
                _http(
                    f"{base}{ep}",
                    method="POST",
                    body=b"{}",
                    headers={**hdrs, "Content-Type": "text/plain"},
                )[0]
                == 415
            )
        assert invoked == []

        assert (
            _http(
                f"{base}/api/runtime/proposals/p1/approve",
                method="POST",
                body={"api_key": secret},
                headers=hdrs,
            )[0]
            == 200
        )
        assert (
            _http(f"{base}/api/runtime/proposals/p2/reject", method="POST", body={}, headers=hdrs)[
                0
            ]
            == 200
        )
        assert (
            _http(
                f"{base}/api/runtime/proposals/p3/oauth-input",
                method="POST",
                body={"value": "   "},
                headers=hdrs,
            )[0]
            == 400
        )
        assert (
            _http(
                f"{base}/api/runtime/proposals/p3/oauth-input",
                method="POST",
                body={"value": "c1"},
                headers=hdrs,
            )[0]
            == 200
        )
        assert (
            _http(
                f"{base}/api/runtime/proposals/bad$id/approve", method="POST", body={}, headers=hdrs
            )[0]
            == 400
        )

        st500, _, raw500 = _http(
            f"{base}/api/runtime/proposals/prop_boom/approve",
            method="POST",
            body={"api_key": secret},
            headers=hdrs,
        )
        assert st500 == 500 and secret not in raw500.decode()
        st400, _, raw400 = _http(
            f"{base}/api/runtime/proposals/prop_valerr/approve",
            method="POST",
            body={"api_key": secret},
            headers=hdrs,
        )
        assert st400 == 400 and secret not in raw400.decode() and "[REDACTED]" in raw400.decode()
        assert len(json.loads(_http(f"{base}/api/threads/thr_1")[2])["proposals"]) == 1

    assert secret not in "\n".join(rec.getMessage() for rec in caplog.records)
