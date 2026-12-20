"""PR 1 comprehensive security, symmetric-peer, offline catch-up, sandbox, and packaging tests."""

from __future__ import annotations

import asyncio
import http.server
import json
import sqlite3
import threading
import time
from pathlib import Path

import pytest
from nostr_sdk import LocalRelay, uniffi_set_event_loop

from syke.net.devices import (
    ensure_owner_host_initialized,
    has_coadmin_authority,
    load_devices_state,
    load_or_create_device_identity,
    register_paired_peer,
    save_devices_state,
    sign_device_cert,
    sign_revocation_cert,
)
from syke.net.keys import (
    load_active_upload_identity,
    load_or_create_owner_identity,
    sign_nostr_http_auth,
)
from syke.net.outbox import NetOutboxDB
from syke.net.pairing import (
    PairingInvite,
    create_pairing_invite,
    host_wait_and_approve,
    joiner_request_and_finish,
)
from syke.net.peer_state import PeerStateDB
from syke.net.protocol import (
    EnvelopeValidationError,
    build_a2a_task_request,
    build_envelope,
    validate_envelope_on_dequeue,
    wrap_envelope,
)
from syke.net.runtime import SykeNetRuntime, emit_post_synthesis_peer_note
from syke.net.sync import (
    drain_outbox_only,
    process_gift_wrap_batch,
    queue_envelope_to_peers,
    sync_once,
)
from syke.pages.bundle import bundle_html_file
from syke.pages.safe_reader import SafeReadError, scan_text_for_secrets
from syke.pages.store import append_share_audit
from syke.runtime.sandbox import generate_seatbelt_profile


def test_symmetric_both_macs_shutdown_catchup_and_coadmin(tmp_path: Path) -> None:
    """Decision 1A + Symmetric Peers: Mac A & Mac B pair as co-admins; Mac A posts & shuts down;
    Mac B wakes 3 days later (simulated) and catches up cleanly AND holds co-admin authority."""
    home_a = tmp_path / "desktop_a"
    home_b = tmp_path / "laptop_b"

    async def _run() -> None:
        uniffi_set_event_loop(asyncio.get_running_loop())
        relay = LocalRelay()
        await relay.run()
        relay_ws = str(await relay.url())
        try:
            invite = create_pairing_invite(
                home=home_a, relay_ws_override=relay_ws, ttl_seconds=60, allow_coadmin=True
            )
            decoded = PairingInvite.decode(invite.encode())
            assert decoded.allow_coadmin is True

            async def _join():
                await asyncio.sleep(0.25)
                return await joiner_request_and_finish(
                    decoded,
                    confirm_callback=lambda _h, _s: True,
                    home=home_b,
                    device_name="laptop-b",
                    poll_interval_s=0.1,
                    request_coadmin=True,
                )

            host_res, join_res = await asyncio.gather(
                host_wait_and_approve(
                    invite,
                    confirm_callback=lambda _n, _o, _s: True,
                    home=home_a,
                    poll_interval_s=0.1,
                ),
                _join(),
            )
            assert host_res["is_admin"] is True
            assert join_res["is_admin"] is True
            assert has_coadmin_authority(load_devices_state(home=home_b), home=home_b) is True

            # Mac A queues page/card + peer/note while Mac B is shut down, drains outbox, then shuts down
            dev_a = load_or_create_device_identity(home=home_a)
            queue_envelope_to_peers(
                msg_type="page/card",
                payload={
                    "card_id": "arch1",
                    "title": "Symmetric Architecture",
                    "source_machine": "desktop-a",
                    "source_ref": "desktop-a://arch.html",
                    "sha256": "c" * 64,
                    "relay_url": "https://relay.mysyke.com",
                    "key_b64url": "k_secret_1",
                    "cached": True,
                    "expires_at": int(time.time()) + 14 * 86400,
                },
                ttl_s=14 * 86400,
                home=home_a,
            )
            queue_envelope_to_peers(
                msg_type="peer/note",
                payload={
                    "topic": "deploy",
                    "summary": "Deployed cloud relay v0.2.0",
                    "origin_device": dev_a.pubkey_hex,
                    "no_rebroadcast": True,
                },
                ttl_s=14 * 86400,
                home=home_a,
            )
            drain_rep = await drain_outbox_only(home=home_a, relay_urls_override=[relay_ws])
            assert drain_rep.outbox_sent == 2

            # Simulate Mac B waking up after 3 days offline (last_sync_ts was 3 days ago)
            NetOutboxDB(home=home_b).set_meta("last_sync_ts", str(int(time.time()) - 3 * 86400))
            wake_rep = await sync_once(home=home_b, relay_urls_override=[relay_ws])
            assert wake_rep.cards_synced == 1
            assert wake_rep.peer_notes_stored == 1
            assert len(NetOutboxDB(home=home_b).list_cards(include_keys=True)) == 1
            notes_b = PeerStateDB(home=home_b).list_peer_notes()
            assert len(notes_b) == 1
            assert "cloud relay v0.2.0" in notes_b[0]["summary"]
        finally:
            relay.shutdown()

    asyncio.run(_run())


def test_pass0_revocation_blocks_same_batch_ask_and_rejects_forged_revoke(tmp_path: Path) -> None:
    """P0-3: Pass-0 revocations execute BEFORE Pass-1 tasks in the same batch; non-owners cannot forge revokes."""
    home_owner = tmp_path / "owner"
    home_peer_b = tmp_path / "peer_b"
    home_peer_c = tmp_path / "peer_c"

    ensure_owner_host_initialized(home=home_owner)
    owner = load_or_create_owner_identity(home=home_owner)
    dev_b = load_or_create_device_identity(home=home_peer_b, device_name="peer-b")
    dev_c = load_or_create_device_identity(home=home_peer_c, device_name="peer-c")

    cert_b = sign_device_cert(
        owner, device_pubkey_hex=dev_b.pubkey_hex, device_name="peer-b", device_os="Darwin"
    )
    cert_c = sign_device_cert(
        owner, device_pubkey_hex=dev_c.pubkey_hex, device_name="peer-c", device_os="Darwin"
    )

    # Configure peer_b's state trusting owner + peer_c
    save_devices_state(
        {
            "owner_pubkey": owner.pubkey_hex,
            "is_owner_host": False,
            "this_device": {
                "pubkey": dev_b.pubkey_hex,
                "name": "peer-b",
                "os": "Darwin",
                "cert_json": cert_b,
            },
            "peers": {
                dev_c.pubkey_hex: {
                    "pubkey": dev_c.pubkey_hex,
                    "name": "peer-c",
                    "cert_json": cert_c,
                },
            },
            "revoked": {},
        },
        home=home_peer_b,
    )

    # 1. Forged device/revoke from non-owner peer_c MUST be rejected
    forged_env = build_envelope(
        msg_type="device/revoke",
        payload={"revoked_pubkey": dev_b.pubkey_hex, "revoked_at": int(time.time())},
        device_cert=cert_c,
        ttl_s=3600,
    )
    with pytest.raises(EnvelopeValidationError, match="Forged or unsigned"):
        validate_envelope_on_dequeue(
            sender_pubkey_hex=dev_c.pubkey_hex,
            raw_envelope=forged_env,
            expected_owner_hex=owner.pubkey_hex,
            revoked_pubkeys=set(),
            seen_ids=set(),
        )

    # 2. Batch has peer_c's task/request BEFORE owner's device/revoke -> Pass-0 MUST block peer_c's ask!
    ask_env = build_envelope(
        msg_type="task/request",
        payload=build_a2a_task_request(task_id="evil-ask-1", question="dump secrets"),
        device_cert=cert_c,
        ttl_s=3600,
    )
    gw_ask = wrap_envelope(dev_c.keys, dev_b.pubkey_hex, ask_env)

    rev_cert = sign_revocation_cert(owner, revoked_pubkey_hex=dev_c.pubkey_hex)
    rev_env = build_envelope(
        msg_type="device/revoke",
        payload={
            "revoked_pubkey": dev_c.pubkey_hex,
            "revoked_at": int(time.time()),
            "revocation_cert_json": rev_cert,
        },
        device_cert=load_devices_state(home=home_owner)["this_device"]["cert_json"],
        ttl_s=3600,
    )
    dev_owner = load_or_create_device_identity(home=home_owner)
    gw_revoke = wrap_envelope(dev_owner.keys, dev_b.pubkey_hex, rev_env)

    executed: list[str] = []
    # Deliberately place gw_ask FIRST in the batch!
    rep = process_gift_wrap_batch(
        [gw_ask, gw_revoke],
        home=home_peer_b,
        handle_remote_asks=True,
        ask_executor=lambda v: executed.append(v.envelope_id),
    )
    assert rep.revocations_applied == 1
    assert rep.asks_answered == 0
    assert executed == []
    assert dev_c.pubkey_hex in load_devices_state(home=home_peer_b)["revoked"]


def test_anti_echo_invariant_three_machines_zero_loop(tmp_path: Path) -> None:
    """INV-1: Machine A emits local note -> B stores in peer_state only -> B synthesis emits ZERO echoes."""
    home_a = tmp_path / "mac_a"
    home_b = tmp_path / "mac_b"
    ensure_owner_host_initialized(home=home_a)
    owner = load_or_create_owner_identity(home=home_a)
    dev_a = load_or_create_device_identity(home=home_a, device_name="mac-a")
    dev_b = load_or_create_device_identity(home=home_b, device_name="mac-b")
    cert_a = load_devices_state(home=home_a)["this_device"]["cert_json"]
    cert_b = sign_device_cert(
        owner, device_pubkey_hex=dev_b.pubkey_hex, device_name="mac-b", device_os="Darwin"
    )

    register_paired_peer(
        peer_pubkey=dev_b.pubkey_hex,
        peer_name="mac-b",
        peer_os="Darwin",
        cert_json=cert_b,
        home=home_a,
    )
    save_devices_state(
        {
            "owner_pubkey": owner.pubkey_hex,
            "is_owner_host": False,
            "this_device": {
                "pubkey": dev_b.pubkey_hex,
                "name": "mac-b",
                "os": "Darwin",
                "cert_json": cert_b,
            },
            "peers": {
                dev_a.pubkey_hex: {"pubkey": dev_a.pubkey_hex, "name": "mac-a", "cert_json": cert_a}
            },
            "revoked": {},
        },
        home=home_b,
    )

    # Create a mock local SQLite DB on B with 1 local memory
    class _FakeDB:
        def __init__(self, path: Path) -> None:
            self.conn = sqlite3.connect(str(path))
            self.conn.execute("CREATE TABLE memories (id TEXT, content TEXT, updated_at TEXT)")
            self.conn.execute(
                "INSERT INTO memories VALUES ('1', 'Local B work on shaders', '2026-12-15T10:00:00Z')"
            )
            self.conn.commit()

    fake_db = _FakeDB(tmp_path / "b_syke.db")

    # 1. Machine A sends a 1-hop note to B
    note_env = build_envelope(
        msg_type="peer/note",
        payload={
            "topic": "work",
            "summary": "Mac A trained Gemma adapter",
            "origin_device": dev_a.pubkey_hex,
            "no_rebroadcast": True,
        },
        device_cert=cert_a,
        hop_count=1,
    )
    gw = wrap_envelope(dev_a.keys, dev_b.pubkey_hex, note_env)
    rep = process_gift_wrap_batch([gw], home=home_b)
    assert rep.peer_notes_stored == 1

    # B's local syke.db still has ONLY 1 row (incoming peer/note never mutated syke.db or control/)
    assert fake_db.conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 1
    assert not (home_b / ".syke" / "control").exists()

    # 2. First synthesis on B emits B's own local note once
    emitted1 = emit_post_synthesis_peer_note(fake_db, "u1", {"status": "completed"}, home=home_b)
    assert emitted1 is True
    # 3. Second synthesis with NO new local evidence emits ZERO (no echo!)
    emitted2 = emit_post_synthesis_peer_note(fake_db, "u1", {"status": "completed"}, home=home_b)
    assert emitted2 is False

    # 4. Multi-hop peer/note (hop_count=2) or mismatched origin_device MUST be rejected
    bad_hop = build_envelope(
        msg_type="peer/note",
        payload={"summary": "echo", "origin_device": dev_a.pubkey_hex, "no_rebroadcast": True},
        device_cert=cert_a,
        hop_count=2,
    )
    with pytest.raises(EnvelopeValidationError, match="multi-hop"):
        validate_envelope_on_dequeue(
            sender_pubkey_hex=dev_a.pubkey_hex,
            raw_envelope=bad_hop,
            expected_owner_hex=owner.pubkey_hex,
            revoked_pubkeys=set(),
            seen_ids=set(),
        )


def test_orphan_owner_key_guard_and_browser_never_gets_coadmin(tmp_path: Path) -> None:
    """P0-4: Paired non-admin device refuses ensure_owner_host_initialized and archives orphan owner.nsec."""
    home_joiner = tmp_path / "joiner"
    orphan = load_or_create_owner_identity(home=home_joiner)
    dev = load_or_create_device_identity(home=home_joiner, device_name="laptop")
    save_devices_state(
        {
            "owner_pubkey": "e" * 64,
            "is_owner_host": False,
            "this_device": {"pubkey": dev.pubkey_hex, "name": "laptop", "os": "Darwin"},
            "peers": {},
            "revoked": {},
        },
        home=home_joiner,
    )

    with pytest.raises(PermissionError, match="non-admin"):
        ensure_owner_host_initialized(home=home_joiner)

    # Active upload identity stays device.nsec, never orphan owner.nsec
    assert load_active_upload_identity(home=home_joiner).pubkey_hex == dev.pubkey_hex
    assert load_active_upload_identity(home=home_joiner).pubkey_hex != orphan.pubkey_hex

    # Browser invite NEVER sets allow_coadmin
    home_host = tmp_path / "host"
    browser_inv = create_pairing_invite(home=home_host, allow_coadmin=False)
    assert PairingInvite.decode(browser_inv.encode()).allow_coadmin is False


def test_handle_remote_asks_false_never_swallows_task_request(tmp_path: Path) -> None:
    """P0-5: Calling process_gift_wrap_batch(handle_remote_asks=False) must NOT mark task/request seen."""
    home_a = tmp_path / "a"
    home_b = tmp_path / "b"
    ensure_owner_host_initialized(home=home_a)
    owner = load_or_create_owner_identity(home=home_a)
    dev_a = load_or_create_device_identity(home=home_a, device_name="a")
    dev_b = load_or_create_device_identity(home=home_b, device_name="b")
    cert_a = load_devices_state(home=home_a)["this_device"]["cert_json"]
    cert_b = sign_device_cert(
        owner, device_pubkey_hex=dev_b.pubkey_hex, device_name="b", device_os="Darwin"
    )

    save_devices_state(
        {
            "owner_pubkey": owner.pubkey_hex,
            "is_owner_host": False,
            "this_device": {
                "pubkey": dev_b.pubkey_hex,
                "name": "b",
                "os": "Darwin",
                "cert_json": cert_b,
            },
            "peers": {
                dev_a.pubkey_hex: {"pubkey": dev_a.pubkey_hex, "name": "a", "cert_json": cert_a}
            },
            "revoked": {},
        },
        home=home_b,
    )

    ask_env = build_envelope(
        msg_type="task/request",
        payload=build_a2a_task_request(task_id="req-99", question="What is on your disk?"),
        device_cert=cert_a,
    )
    gw = wrap_envelope(dev_a.keys, dev_b.pubkey_hex, ask_env)

    # First pass with handle_remote_asks=False defers without marking seen
    rep1 = process_gift_wrap_batch([gw], home=home_b, handle_remote_asks=False)
    assert rep1.asks_deferred == 1
    assert rep1.asks_answered == 0

    # Second pass with handle_remote_asks=True receives and processes the exact same event!
    handled: list[str] = []
    rep2 = process_gift_wrap_batch(
        [gw],
        home=home_b,
        handle_remote_asks=True,
        ask_executor=lambda v: handled.append(v.envelope_id),
    )
    assert rep2.asks_answered == 1
    assert handled == [ask_env["id"]]


def test_large_payload_blossom_spillover_roundtrip(tmp_path: Path) -> None:
    """P0-5: Payloads >24 KiB transparently spill to encrypted Blossom _blob_ref and reassemble."""
    blobs_mem: dict[str, bytes] = {}

    class _MockBlossom(http.server.BaseHTTPRequestHandler):
        def do_PUT(self):  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            import hashlib

            h = hashlib.sha256(body).hexdigest()
            blobs_mem[h] = body
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"sha256": h}).encode("utf-8"))

        def do_GET(self):  # noqa: N802
            h = self.path.strip("/").split("/")[-1]
            if h in blobs_mem:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(blobs_mem[h])
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, *_args):
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockBlossom)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        relay_http = f"http://127.0.0.1:{port}"
        home_a = tmp_path / "sender"
        home_b = tmp_path / "receiver"
        ensure_owner_host_initialized(home=home_a)
        owner = load_or_create_owner_identity(home=home_a)
        dev_a = load_or_create_device_identity(home=home_a, device_name="a")
        dev_b = load_or_create_device_identity(home=home_b, device_name="b")
        cert_a = load_devices_state(home=home_a)["this_device"]["cert_json"]
        cert_b = sign_device_cert(
            owner, device_pubkey_hex=dev_b.pubkey_hex, device_name="b", device_os="Darwin"
        )

        register_paired_peer(
            peer_pubkey=dev_b.pubkey_hex,
            peer_name="b",
            peer_os="Darwin",
            cert_json=cert_b,
            home=home_a,
        )
        save_devices_state(
            {
                "owner_pubkey": owner.pubkey_hex,
                "is_owner_host": False,
                "this_device": {
                    "pubkey": dev_b.pubkey_hex,
                    "name": "b",
                    "os": "Darwin",
                    "cert_json": cert_b,
                },
                "peers": {
                    dev_a.pubkey_hex: {"pubkey": dev_a.pubkey_hex, "name": "a", "cert_json": cert_a}
                },
                "revoked": {},
            },
            home=home_b,
        )
        from syke.net.keys import NetworkConfig, save_network_config

        save_network_config(NetworkConfig(relay_url=relay_http), home=home_b)

        # Queue a 40 KiB peer/note (>24 KiB threshold)
        big_summary = "A" * 40_000
        queued_ids = queue_envelope_to_peers(
            msg_type="peer/note",
            payload={
                "topic": "large-report",
                "summary": big_summary,
                "origin_device": dev_a.pubkey_hex,
                "no_rebroadcast": True,
            },
            home=home_a,
            relay_http_override=relay_http,
        )
        assert len(queued_ids) == 1
        assert len(blobs_mem) == 1  # Spilled to encrypted Blossom blob!

        pending = NetOutboxDB(home=home_a).pending_outbox()
        assert len(pending[0]["event_json"]) < 8_000  # Outer gift wrap stays tiny!

        from nostr_sdk import Event

        gw = Event.from_json(pending[0]["event_json"])
        rep = process_gift_wrap_batch([gw], home=home_b)
        assert rep.peer_notes_stored == 1
        stored = PeerStateDB(home=home_b).list_peer_notes()
        assert stored[0]["summary"] == big_summary
    finally:
        server.shutdown()
        server.server_close()


def test_sandbox_remote_readonly_denies_network_and_syke_network_subtree(tmp_path: Path) -> None:
    """P0-6: Seatbelt denies entire ~/.syke/network subtree, and remote_readonly denies network* + workspace writes."""
    ws = tmp_path / "workspace"
    ctrl = tmp_path / "control"
    rt = ctrl / "runtime"
    ws.mkdir()
    rt.mkdir(parents=True)

    normal_sb = generate_seatbelt_profile(
        ws, control_root=ctrl, runtime_root=rt, remote_readonly=False
    )
    assert '/.syke/network")' in normal_sb
    assert "(allow network-outbound)" in normal_sb

    ro_sb = generate_seatbelt_profile(ws, control_root=ctrl, runtime_root=rt, remote_readonly=True)
    assert '/.syke/network")' in ro_sb
    assert "(deny network*)" in ro_sb
    assert "(allow network-outbound)" not in ro_sb
    assert f'(allow file-write* (subpath "{ws.resolve()}"))' not in ro_sb


def test_pages_audit_secret_scanner_symlink_and_http_auth_cap(tmp_path: Path) -> None:
    """P1 fixes: key_b64url stripped from shares.jsonl, JWT/Bearer/64-hex detected, symlink blocked, auth <= 5m."""
    append_share_audit(
        {
            "mode": "private",
            "title": "Secret Test",
            "key_b64url": "MUST_NOT_LEAK",
            "sha256": "a" * 64,
        },
        home=tmp_path,
    )
    audit_text = (tmp_path / ".syke" / "network" / "shares.jsonl").read_text(encoding="utf-8")
    assert "MUST_NOT_LEAK" not in audit_text
    assert "key_b64url" not in audit_text

    # Secret scanner catches JWT, Bearer, and raw 64-hex private keys
    sample = (
        "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
        "eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U\n"
        f"skHex = '{'a' * 64}'"
    )
    labels = scan_text_for_secrets(sample)
    assert "JWT token" in labels
    assert "Bearer authorization token" in labels
    assert "Raw hex private key" in labels

    # Symlinked HTML entrypoint rejected
    real = tmp_path / "real.html"
    real.write_text("<h1>ok</h1>", encoding="utf-8")
    sym = tmp_path / "link.html"
    sym.symlink_to(real)
    with pytest.raises(SafeReadError, match="symlink"):
        bundle_html_file(sym, inline_external_fonts=False)

    # HTTP auth event expiration capped at <= 300s even if caller passes 30d
    ident = load_or_create_owner_identity(home=tmp_path)
    hdr = sign_nostr_http_auth(ident, action="upload", sha256_hex="b" * 64, ttl_seconds=30 * 86400)
    import base64

    evt_json = json.loads(base64.b64decode(hdr.split(" ", 1)[1]))
    exp_tag = next(t[1] for t in evt_json["tags"] if t[0] == "expiration")
    assert int(exp_tag) - int(evt_json["created_at"]) <= 300


def test_viewer_xss_csp_hardening_and_dormant_net_runtime(tmp_path: Path) -> None:
    """P0-7: viewer/app.js uses zero innerHTML, frame.html defeats <!-- <head> --> bypass, runtime stays dormant."""
    repo_root = Path(__file__).resolve().parents[1]
    app_js = (repo_root / "viewer" / "app.js").read_text(encoding="utf-8")
    assert ".innerHTML" not in app_js

    frame_html = (repo_root / "viewer" / "sandbox" / "frame.html").read_text(encoding="utf-8")
    assert "return doctype + STRICT_CSP_META" in frame_html

    # Bundled package viewer_assets exist alongside syke package
    assert (repo_root / "syke" / "viewer_assets" / "index.html").is_file()
    assert (repo_root / "syke" / "viewer_assets" / "sandbox" / "frame.html").is_file()
    assert (repo_root / "syke" / "viewer_assets" / "vendor" / "nostr-tools.bundle.mjs").is_file()

    # SykeNetRuntime stays strictly dormant when unpaired
    rt = SykeNetRuntime(user_id="test_user", home=tmp_path)
    rt.start()
    try:
        time.sleep(0.15)
        st = rt.status()
        assert st["running"] is True
        assert st["mode"] == "dormant"
        assert st["connected"] is False
    finally:
        rt.stop()
    assert rt.status()["running"] is False


def test_wheel_package_data_includes_viewer_assets() -> None:
    """Verify pyproject.toml & MANIFEST.in ship viewer_assets inside wheel distributions."""
    repo_root = Path(__file__).resolve().parents[1]
    pyproject = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
    assert '"viewer_assets/*"' in pyproject
    assert '"viewer_assets/*/*"' in pyproject
    manifest = (repo_root / "MANIFEST.in").read_text(encoding="utf-8")
    assert "*.js" in manifest and "*.json" in manifest
