"""Real-invariant tests for E2EE mesh crypto, device certs, live LocalRelay pairing/sync/ask,
Blossom spillover, streaming/steering, runtime control, and peer hygiene."""

from __future__ import annotations

import asyncio
import hashlib
import http.server
import json
import logging
import shutil
import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from cryptography.exceptions import InvalidTag
from nostr_sdk import Event, Keys, LocalRelay, uniffi_set_event_loop

from syke.cli_support.exit_codes import EXIT_PEER_UNAVAILABLE, EXIT_PENDING
from syke.entrypoint import cli
from syke.net import ask_remote, crypto, devices, keys, pairing, protocol, qr, runtime, sync
from syke.net.outbox import NetOutboxDB
from syke.net.peer_state import PeerStateDB
from syke.pages.safe_reader import SafeReadError
from syke.pages.store import upsert_pin
from syke.runtime.threads import ThreadManager
from syke.spaces import add_space

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _reset_sync_globals():
    sync.set_thread_manager(None)
    sync.set_runtime_control_handlers(approve=None, reject=None, oauth_input=None)
    sync.set_remote_proposals_handler(None)
    try:
        yield
    finally:
        sync.set_thread_manager(None)
        sync.set_runtime_control_handlers(approve=None, reject=None, oauth_input=None)
        sync.set_remote_proposals_handler(None)


def _cert(owner: Any, pk: str, name: str, os_name: str = "Darwin") -> str:
    return devices.sign_device_cert(
        owner, device_pubkey_hex=pk, device_name=name, device_os=os_name
    )


def _reg(
    home: Path, pk: str, name: str, cert: str, *, os_name: str = "Darwin", admin: bool = False
):
    devices.register_paired_peer(
        peer_pubkey=pk, peer_name=name, peer_os=os_name, cert_json=cert, is_admin=admin, home=home
    )


def _setup_mesh(tmp_path: Path, peer_names: tuple[str, ...] = ("phone",)) -> dict[str, Any]:
    """Create owner host ('workstation') and paired peers signed by the same owner key."""
    h_home = tmp_path / "host"
    devices.ensure_owner_host_initialized(home=h_home)
    owner = keys.load_or_create_owner_identity(home=h_home)
    h_dev = devices.load_or_create_device_identity(home=h_home, device_name="workstation")
    h_cert = _cert(owner, h_dev.pubkey_hex, "workstation")
    st = devices.load_devices_state(home=h_home)
    st["this_device"].update({"name": "workstation", "cert_json": h_cert})
    devices.save_devices_state(st, home=h_home)

    h_entry = {
        "pubkey": h_dev.pubkey_hex,
        "name": "workstation",
        "os": "Darwin",
        "cert_json": h_cert,
    }
    peers: dict[str, dict[str, Any]] = {}
    for name in peer_names:
        ph = tmp_path / f"peer_{name}"
        pd = devices.load_or_create_device_identity(home=ph, device_name=name)
        pc = _cert(owner, pd.pubkey_hex, name)
        _reg(h_home, pd.pubkey_hex, name, pc)
        p_entry = {"pubkey": pd.pubkey_hex, "name": name, "os": "Darwin", "cert_json": pc}
        p_state = {
            "owner_pubkey": owner.pubkey_hex,
            "is_owner_host": False,
            "this_device": p_entry,
            "peers": {h_dev.pubkey_hex: h_entry},
            "revoked": {},
        }
        devices.save_devices_state(p_state, home=ph)
        peers[name] = {"home": ph, "dev": pd, "cert": pc}
    return {"owner": owner, "home": h_home, "dev": h_dev, "cert": h_cert, "peers": peers}


def _val(
    spk: str,
    raw: dict[str, Any],
    opk: str,
    *,
    rev: set[str] | None = None,
    seen: set[str] | None = None,
):
    return protocol.validate_envelope_on_dequeue(
        sender_pubkey_hex=spk,
        raw_envelope=raw,
        expected_owner_hex=opk,
        revoked_pubkeys=rev or set(),
        seen_ids=seen if seen is not None else set(),
    )


def _wrap(sender: Any, dst: str, cert: str, mtype: str, payload: dict[str, Any], **kw: Any):
    env = protocol.build_envelope(msg_type=mtype, payload=payload, device_cert=cert, **kw)
    return protocol.wrap_envelope(sender.keys, dst, env), env


def _ask_env(spk: str, name: str, tid: str, q: str, ctx: str | None = None):
    p = protocol.build_a2a_task_request(task_id=tid, question=q, sender_name=name, context_id=ctx)
    return protocol.ValidatedEnvelope(
        sender_pubkey=spk,
        sender_name=name,
        envelope_id=f"env-{tid}",
        msg_type="task/request",
        wire_type="task/request",
        proto="syke.protocol.v2",
        sent_at=int(time.time()),
        ttl_s=600,
        hop_count=1,
        visited_pubkeys=(),
        payload=p,
    )


def _envelopes(rx_keys: Any, home: Path, mtype: str | None = None) -> list[dict[str, Any]]:
    out = []
    for row in NetOutboxDB(home=home).pending_outbox():
        _, raw = protocol.unwrap_gift_wrap(rx_keys, Event.from_json(row["event_json"]))
        if mtype is None or raw["type"] == mtype:
            out.append(raw)
    return out


def test_blob_v1_crypto_device_certs_envelope_walls_and_push_tag(tmp_path: Path) -> None:
    enc = crypto.encrypt_html_blob("<h1>Hello</h1>", title="Greet", source_ref="box://hi.html")
    html, meta = crypto.decrypt_html_blob(enc.ciphertext, key=enc.key, expected_sha256=enc.sha256)
    assert html == "<h1>Hello</h1>" and meta["title"] == "Greet"
    bad = bytearray(enc.ciphertext)
    bad[-1] ^= 0xFF
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        crypto.decrypt_html_blob(bytes(bad), key=enc.key, expected_sha256=enc.sha256)
    with pytest.raises(InvalidTag):
        crypto.decrypt_html_blob(bytes(bad), key=enc.key)

    mesh = _setup_mesh(tmp_path, ("laptop",))
    opk, da = mesh["owner"].pubkey_hex, mesh["dev"]
    db, cb = mesh["peers"]["laptop"]["dev"], mesh["peers"]["laptop"]["cert"]
    claims = devices.verify_device_cert(
        cb, expected_owner_hex=opk, expected_device_hex=db.pubkey_hex
    )
    assert claims["device_name"] == "laptop" and claims["role"] == "own_device"
    with pytest.raises(ValueError, match="revoked"):
        devices.verify_device_cert(
            cb,
            expected_owner_hex=opk,
            expected_device_hex=db.pubkey_hex,
            revoked_pubkeys={db.pubkey_hex},
        )

    # wrap_envelope ["push", "1"] is strictly opt-in
    env = protocol.build_envelope(
        msg_type="page/card", payload={"title": "P", "sha256": "a" * 64}, device_cert=cb
    )
    gw0 = protocol.wrap_envelope(db.keys, da.pubkey_hex, env)
    assert not any(t and t[0] == "push" for t in json.loads(gw0.as_json())["tags"])
    gw1 = protocol.wrap_envelope(db.keys, da.pubkey_hex, env, notify=True)
    assert ["push", "1"] in json.loads(gw1.as_json())["tags"]

    # validate_envelope_on_dequeue: valid, replay, TTL expired, revoked, hop_count > 2
    spk, raw = protocol.unwrap_gift_wrap(da.keys, gw1)
    seen: set[str] = set()
    v = _val(spk, raw, opk, seen=seen)
    assert v.msg_type == "page/card" and v.payload["title"] == "P"
    seen.add(v.envelope_id)

    with pytest.raises(protocol.EnvelopeValidationError, match="Replay"):
        _val(spk, raw, opk, seen=seen)
    stale = protocol.build_envelope(
        msg_type="page/card", payload={}, device_cert=cb, ttl_s=60, sent_at=int(time.time()) - 500
    )
    with pytest.raises(protocol.EnvelopeValidationError, match="expired"):
        _val(db.pubkey_hex, stale, opk)
    fresh = protocol.build_envelope(msg_type="page/card", payload={}, device_cert=cb)
    with pytest.raises(protocol.EnvelopeValidationError, match="revoked"):
        _val(db.pubkey_hex, fresh, opk, rev={db.pubkey_hex})
    loop = protocol.build_envelope(
        msg_type="task/request", payload={"question": "p"}, device_cert=cb, hop_count=3
    )
    with pytest.raises(protocol.EnvelopeValidationError, match="hop_count"):
        _val(db.pubkey_hex, loop, opk)


def test_live_local_relay_pairing_coadmin_relay_persist_sleep_sync_and_revoke(
    tmp_path: Path,
) -> None:
    ha, hb = tmp_path / "desktop_a", tmp_path / "laptop_b"

    async def _run() -> None:
        uniffi_set_event_loop(asyncio.get_running_loop())
        relay = LocalRelay()
        await relay.run()
        rws = str(await relay.url())
        try:
            keys.save_network_config(
                keys.NetworkConfig(relay_url="https://custom.relay.example"), home=ha
            )
            inv = pairing.create_pairing_invite(
                home=ha, relay_ws_override=rws, ttl_seconds=60, allow_coadmin=True
            )
            dec = pairing.PairingInvite.decode(inv.encode())
            assert dec.nonce == inv.nonce and dec.allow_coadmin

            async def _join():
                await asyncio.sleep(0.25)
                return await pairing.joiner_request_and_finish(
                    dec,
                    confirm_callback=lambda *_: True,
                    home=hb,
                    device_name="laptop-b",
                    poll_interval_s=0.1,
                    request_coadmin=True,
                )

            h_res, j_res = await asyncio.gather(
                pairing.host_wait_and_approve(
                    inv, confirm_callback=lambda *_: True, home=ha, poll_interval_s=0.1
                ),
                _join(),
            )
            assert (
                h_res["safety_code"] == j_res["safety_code"]
                and h_res["is_admin"]
                and j_res["is_admin"]
            )
            assert devices.has_coadmin_authority(devices.load_devices_state(home=hb), home=hb)

            cfg_b = keys.load_network_config(home=hb)
            assert (
                cfg_b.relay_url == "https://custom.relay.example"
                and rws.rstrip("/") in cfg_b.ws_relays
            )

            da = devices.load_or_create_device_identity(home=ha)
            card = {
                "card_id": "a1",
                "title": "Sym",
                "sha256": "c" * 64,
                "relay_url": "https://custom.relay.example",
                "key_b64url": "k_sec",
                "cached": True,
                "expires_at": int(time.time()) + 86400,
            }
            note = {
                "topic": "deploy",
                "summary": "Relay v0.2",
                "origin_device": da.pubkey_hex,
                "no_rebroadcast": True,
            }
            sync.queue_envelope_to_peers(
                msg_type="page/card", payload=card, ttl_s=14 * 86400, home=ha
            )
            sync.queue_envelope_to_peers(
                msg_type="peer/note", payload=note, ttl_s=14 * 86400, home=ha
            )
            assert (
                await sync.drain_outbox_only(home=ha, relay_urls_override=[rws])
            ).outbox_sent == 2

            NetOutboxDB(home=hb).set_meta("last_sync_ts", str(int(time.time()) - 3 * 86400))
            wake = await sync.sync_once(home=hb, relay_urls_override=[rws])
            assert wake.cards_synced == 1 and wake.peer_notes_stored == 1
            assert NetOutboxDB(home=hb).list_cards(include_keys=True)[0]["key_b64url"] == "k_sec"
            assert "Relay v0.2" in PeerStateDB(home=hb).list_peer_notes()[0]["summary"]

            rev_pk, st_a = devices.revoke_device("laptop-b", home=ha)
            assert rev_pk in st_a["revoked"] and rev_pk not in st_a["peers"]
        finally:
            relay.shutdown()

    asyncio.run(_run())

    # Orphan owner key guard on non-admin joiner & browser invite never gets co-admin
    hna = tmp_path / "non_admin"
    orphan = keys.load_or_create_owner_identity(home=hna)
    dna = devices.load_or_create_device_identity(home=hna, device_name="laptop")
    st_na = {
        "owner_pubkey": "e" * 64,
        "is_owner_host": False,
        "this_device": {"pubkey": dna.pubkey_hex, "name": "laptop", "os": "Darwin"},
        "peers": {},
        "revoked": {},
    }
    devices.save_devices_state(st_na, home=hna)
    with pytest.raises(PermissionError, match="non-admin"):
        devices.ensure_owner_host_initialized(home=hna)
    assert (
        keys.load_active_upload_identity(home=hna).pubkey_hex == dna.pubkey_hex != orphan.pubkey_hex
    )
    assert not pairing.PairingInvite.decode(
        pairing.create_pairing_invite(home=ha, allow_coadmin=False).encode()
    ).allow_coadmin


def test_pass0_revocation_anti_echo_deferral_and_backfill_dedupe(tmp_path: Path) -> None:
    mesh = _setup_mesh(tmp_path, ("peer_b", "peer_c"))
    owner, opk = mesh["owner"], mesh["owner"].pubkey_hex
    hh, hd, hc = mesh["home"], mesh["dev"], mesh["cert"]
    pb, pc = mesh["peers"]["peer_b"], mesh["peers"]["peer_c"]

    st_b = devices.load_devices_state(home=pb["home"])
    st_b["peers"][pc["dev"].pubkey_hex] = {
        "pubkey": pc["dev"].pubkey_hex,
        "name": "peer_c",
        "cert_json": pc["cert"],
    }
    devices.save_devices_state(st_b, home=pb["home"])

    # Forged non-owner revoke rejected; Pass-0 blocks peer_c ask even when first in batch
    forged = protocol.build_envelope(
        msg_type="device/revoke",
        payload={"revoked_pubkey": pb["dev"].pubkey_hex},
        device_cert=pc["cert"],
    )
    with pytest.raises(protocol.EnvelopeValidationError, match="Forged or unsigned"):
        _val(pc["dev"].pubkey_hex, forged, opk)

    ask_p = protocol.build_a2a_task_request(task_id="e1", question="dump")
    gw_ask, _ = _wrap(pc["dev"], pb["dev"].pubkey_hex, pc["cert"], "task/request", ask_p)
    rev_p = {
        "revoked_pubkey": pc["dev"].pubkey_hex,
        "revoked_at": int(time.time()),
        "revocation_cert_json": devices.sign_revocation_cert(
            owner, revoked_pubkey_hex=pc["dev"].pubkey_hex
        ),
    }
    gw_rev, _ = _wrap(hd, pb["dev"].pubkey_hex, hc, "device/revoke", rev_p)
    ran: list[str] = []
    rep = sync.process_gift_wrap_batch(
        [gw_ask, gw_rev],
        home=pb["home"],
        handle_remote_asks=True,
        ask_executor=lambda v: ran.append(v.envelope_id),
    )
    assert rep.revocations_applied == 1 and rep.asks_answered == 0 and ran == []

    # Anti-echo INV-1: peer/note partitioned from control/, snapshot overwrites old snapshots
    # while keeping explicit record milestones, zero echo on repeat, hop=2 & v1 blocked
    conn = sqlite3.connect(str(tmp_path / "b.db"))
    conn.execute("CREATE TABLE memories (id TEXT, content TEXT, updated_at TEXT)")
    conn.execute("INSERT INTO memories VALUES ('1','Shaders','2026-12-15T10:00:00Z')")
    conn.commit()
    db = type("_DB", (), {"conn": conn})()
    old_snap = {
        "topic": "synthesis",
        "summary": "Old chopped snapshot blob",
        "origin_device": hd.pubkey_hex,
        "no_rebroadcast": True,
    }
    record_note = {
        "topic": "record",
        "summary": "Explicit shared milestone",
        "origin_device": hd.pubkey_hex,
        "no_rebroadcast": True,
    }
    new_snap = {
        "topic": "memex",
        "summary": "## Projects\n- Real peer MEMEX mirror",
        "origin_device": hd.pubkey_hex,
        "no_rebroadcast": True,
    }
    gw_old, _ = _wrap(hd, pb["dev"].pubkey_hex, hc, "peer/note", old_snap, hop_count=1)
    gw_rec, _ = _wrap(hd, pb["dev"].pubkey_hex, hc, "peer/note", record_note, hop_count=1)
    gw_new, _ = _wrap(hd, pb["dev"].pubkey_hex, hc, "peer/note", new_snap, hop_count=1)
    assert (
        sync.process_gift_wrap_batch([gw_old, gw_rec, gw_new], home=pb["home"]).peer_notes_stored
        == 3
    )
    peer_md_path = pb["home"] / ".syke/mesh/peers/workstation.md"
    assert peer_md_path.is_file() and not (pb["home"] / ".syke/control").exists()
    peer_md = peer_md_path.read_text(encoding="utf-8")
    assert "Real peer MEMEX mirror" in peer_md
    assert "Explicit shared milestone" in peer_md
    assert "Old chopped snapshot blob" not in peer_md
    assert (
        runtime.emit_post_synthesis_peer_note(db, "u1", {"status": "completed"}, home=pb["home"])
        is True
    )
    assert (
        runtime.emit_post_synthesis_peer_note(db, "u1", {"status": "completed"}, home=pb["home"])
        is False
    )
    conn.close()
    with pytest.raises(protocol.EnvelopeValidationError, match="multi-hop"):
        _val(
            hd.pubkey_hex,
            protocol.build_envelope(
                msg_type="peer/note", payload=new_snap, device_cert=hc, hop_count=2
            ),
            opk,
        )
    with pytest.raises(protocol.EnvelopeValidationError, match="Unsupported protocol"):
        _val(
            hd.pubkey_hex,
            {
                "proto": "syke.protocol.v1",
                "type": "memex_delta",
                "id": "v1-old",
                "sent_at": int(time.time()),
                "ttl_s": 60,
                "hop_count": 1,
                "device_cert": hc,
                "payload": new_snap,
            },
            opk,
        )

    # handle_remote_asks=False never swallows task/request
    gw_d, env_d = _wrap(
        hd,
        pb["dev"].pubkey_hex,
        hc,
        "task/request",
        protocol.build_a2a_task_request(task_id="d1", question="Hi"),
    )
    assert (
        sync.process_gift_wrap_batch(
            [gw_d], home=pb["home"], handle_remote_asks=False
        ).asks_deferred
        == 1
    )
    got: list[str] = []
    assert (
        sync.process_gift_wrap_batch(
            [gw_d],
            home=pb["home"],
            handle_remote_asks=True,
            ask_executor=lambda v: got.append(v.envelope_id),
        ).asks_answered
        == 1
    )
    assert got == [env_d["id"]]

    # backfill_cards_to_peers dedupes sha256 & skips expired
    now = int(time.time())
    for p in (
        {
            "id": "p1",
            "title": "A",
            "source_path": "/tmp/a.html",
            "sha256": "1" * 64,
            "relay_url": "https://r.t",
            "key_b64url": "k1",
            "expires_at": now + 3600,
        },
        {
            "id": "p2",
            "title": "E",
            "source_path": "/tmp/b.html",
            "sha256": "2" * 64,
            "relay_url": "https://r.t",
            "key_b64url": "k2",
            "expires_at": now - 60,
        },
    ):
        upsert_pin(p, home=hh)
    ob = NetOutboxDB(home=hh)
    for c in (
        {
            "card_id": "c1",
            "sha256": "3" * 64,
            "relay_url": "https://r.t",
            "key_b64url": "k3",
            "expires_at": now + 3600,
        },
        {
            "card_id": "dup",
            "sha256": "1" * 64,
            "relay_url": "https://r.t",
            "key_b64url": "k1",
            "expires_at": now + 3600,
        },
    ):
        ob.upsert_card(c)
    assert sync.backfill_cards_to_peers(target_pubkeys=[pb["dev"].pubkey_hex], home=hh) == 2


def test_blossom_spillover_roundtrip_and_resolve_blob_ref_ssrf_wall(tmp_path: Path) -> None:
    blobs: dict[str, bytes] = {}

    class _H(http.server.BaseHTTPRequestHandler):
        def do_PUT(self):  # noqa: N802
            b = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            h = hashlib.sha256(b).hexdigest()
            blobs[h] = b
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"sha256": h}).encode())

        def do_GET(self):  # noqa: N802
            h = self.path.strip("/").split("/")[-1]
            self.send_response(200 if h in blobs else 404)
            self.end_headers()
            if h in blobs:
                self.wfile.write(blobs[h])

        def log_message(self, *_a):
            return

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H)
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        mesh = _setup_mesh(tmp_path, ("rx",))
        rx_home = mesh["peers"]["rx"]["home"]
        keys.save_network_config(keys.NetworkConfig(relay_url=url), home=rx_home)
        big = "A" * 40_000
        note = {
            "topic": "big",
            "summary": big,
            "origin_device": mesh["dev"].pubkey_hex,
            "no_rebroadcast": True,
        }
        assert (
            len(
                sync.queue_envelope_to_peers(
                    msg_type="peer/note", payload=note, home=mesh["home"], relay_http_override=url
                )
            )
            == 1
        )
        pending = NetOutboxDB(home=mesh["home"]).pending_outbox()
        assert len(blobs) == 1 and len(pending[0]["event_json"]) < 8_000
        assert (
            sync.process_gift_wrap_batch(
                [Event.from_json(pending[0]["event_json"])], home=rx_home
            ).peer_notes_stored
            == 1
        )
        assert PeerStateDB(home=rx_home).list_peer_notes()[0]["summary"] == big
    finally:
        srv.shutdown()
        srv.server_close()

    for sha in ("../etc/passwd", "short", "G" * 64):
        with pytest.raises(ValueError, match="sha256"):
            sync._resolve_blob_ref_if_present(
                {"_blob_ref": {"sha256": sha, "relay_url": "https://r.t", "key_b64url": "AA"}},
                home=tmp_path,
            )
    for bad in (
        "http://169.254.169.254/",
        "http://127.0.0.1:8765",
        "https://192.168.1.10",
        "https://localhost:9",
    ):
        with pytest.raises((SafeReadError, ValueError)):
            sync._resolve_blob_ref_if_present(
                {"_blob_ref": {"sha256": "a" * 64, "relay_url": bad, "key_b64url": "AA"}},
                home=tmp_path,
            )
    keys.save_network_config(keys.NetworkConfig(relay_url="http://127.0.0.1:18080"), home=tmp_path)
    assert (
        sync._validate_blob_ref_relay_url("http://127.0.0.1:18080", home=tmp_path)
        == "http://127.0.0.1:18080"
    )


def test_live_local_relay_zero_ssh_remote_ask_awake_asleep_and_hop_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ha, hb = tmp_path / "laptop_a", tmp_path / "workstation_b"
    ha.mkdir()
    hb.mkdir()
    relay = LocalRelay()

    async def _start() -> str:
        uniffi_set_event_loop(asyncio.get_running_loop())
        await relay.run()
        return str(await relay.url())

    ws_url = asyncio.run(_start())
    http_url = ws_url.replace("ws://", "http://")
    try:
        owner = keys.load_or_create_owner_identity(home=ha)
        keys.install_coadmin_owner_key(
            owner.keys.secret_key().to_hex(), expected_owner_pubkey_hex=owner.pubkey_hex, home=hb
        )
        for h, name in ((ha, "laptop-a"), (hb, "workstation-b")):
            st = devices.ensure_owner_host_initialized(home=h)
            st["this_device"]["name"] = name
            devices.save_devices_state(st, home=h)
            keys.save_network_config(keys.NetworkConfig(relay_url=http_url), home=h)
        da, db = (
            devices.load_or_create_device_identity(home=ha),
            devices.load_or_create_device_identity(home=hb),
        )
        _reg(
            ha,
            db.pubkey_hex,
            "workstation-b",
            _cert(owner, db.pubkey_hex, "workstation-b"),
            admin=True,
        )
        _reg(hb, da.pubkey_hex, "laptop-a", _cert(owner, da.pubkey_hex, "laptop-a"), admin=True)
        PeerStateDB(home=ha).upsert_peer_card(
            peer_pubkey=db.pubkey_hex,
            peer_name="workstation-b",
            os_name="Darwin",
            origin_seq=1,
            capabilities={"remote_ask": True, "protocol": "syke.protocol.v2"},
            last_seen_at=int(time.time()),
        )
        monkeypatch.setenv("HOME", str(ha))
        monkeypatch.setenv("SYKE_RELAY_URL", http_url)
        r = CliRunner()

        assert (
            json.loads(r.invoke(cli, ["ask", "--on", "ghost", "hi?", "--json"]).output)["error"][
                "code"
            ]
            == "PEER_NOT_FOUND"
        )
        monkeypatch.setenv("SYKE_ASK_HOP", "2")
        assert (
            json.loads(r.invoke(cli, ["ask", "--on", "workstation", "x?", "--json"]).output)[
                "error"
            ]["code"]
            == "HOP_LIMIT_EXCEEDED"
        )
        monkeypatch.delenv("SYKE_ASK_HOP")

        nq = r.invoke(
            cli, ["ask", "--on", "workstation", "up?", "--ack-timeout", "1", "--no-queue", "--json"]
        )
        assert (
            nq.exit_code == EXIT_PEER_UNAVAILABLE
            and json.loads(nq.output)["error"]["code"] == "PEER_ASLEEP"
        )

        q_res = r.invoke(
            cli, ["ask", "--on", "workstation", "overnight?", "--ack-timeout", "1", "--json"]
        )
        assert q_res.exit_code == EXIT_PENDING
        jid = json.loads(q_res.output)["job_id"]

        def _exec_b(v: protocol.ValidatedEnvelope) -> None:
            rid, qt = protocol.extract_task_question(v.payload)
            res = protocol.build_a2a_task_result(
                task_id=rid or v.envelope_id, ok=True, answer=f"B: {qt}", machine="workstation-b"
            )
            sync.queue_envelope_to_peers(
                msg_type="task/result",
                payload=res,
                target_pubkeys=[v.sender_pubkey],
                hop_count=v.hop_count + 1,
                home=hb,
            )

        async def _wake() -> None:
            uniffi_set_event_loop(asyncio.get_running_loop())
            await sync.sync_once(home=hb, ask_executor=_exec_b, relay_urls_override=[ws_url])

        asyncio.run(_wake())
        done = r.invoke(cli, ["ask", "--job", jid, "--json"])
        assert done.exit_code == 0 and "B: overnight?" in json.loads(done.output)["answer"]
    finally:
        relay.shutdown()


def test_qr_sp2_node_jsqr_sas_parity_orphan_recovery_and_hop_cycle(tmp_path: Path) -> None:
    devices.ensure_owner_host_initialized(home=tmp_path)
    keys.save_network_config(
        keys.NetworkConfig(relay_url="https://relay.mysyke.com"), home=tmp_path
    )
    inv = pairing.create_pairing_invite(home=tmp_path, allow_coadmin=False)
    code = inv.encode()
    assert code.startswith("sp2_") and pairing.PairingInvite.decode(code) == inv
    url = f"https://view.mysyke.com/?p={code}"
    qr_obj = qr.make_qr(url)

    if shutil.which("node"):
        rows = [list(r) for r in qr_obj.matrix_iter(border=4)]
        s, h, w = 4, len(rows) * 4, len(rows[0]) * 4
        rgba = [
            v
            for y in range(h)
            for x in range(w)
            for v in ((0, 0, 0, 255) if rows[y // s][x // s] else (255, 255, 255, 255))
        ]
        joiner = "e" * 64
        script = (
            f'import fs from "fs"; import jsQR from {json.dumps(str(REPO_ROOT / "viewer/vendor/jsqr.mjs"))};'
            f"import {{decodePairingCode,computeSafetyCode}} from {json.dumps(str(REPO_ROOT / 'viewer/peer_client.js'))};"
            "const d=JSON.parse(fs.readFileSync(0,'utf8')), out=jsQR(new Uint8ClampedArray(d.rgba),d.w,d.h);"
            "if(!out) process.exit(2); const dec=decodePairingCode(out.data);"
            f"const sas=await computeSafetyCode(dec.ownerPubkey,{json.dumps(joiner)},dec.nonce);"
            "console.log(JSON.stringify({url:out.data,dec,sas}));"
        )
        res = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            input=json.dumps({"w": w, "h": h, "rgba": rgba}),
            capture_output=True,
            text=True,
            check=True,
        )
        p = json.loads(res.stdout)
        assert p["url"] == url and p["dec"]["ownerPubkey"] == inv.owner_pubkey
        assert p["sas"] == pairing.compute_safety_code(inv.owner_pubkey, joiner, inv.nonce)

    pk = Keys.generate().public_key().to_hex()
    owner = keys.load_or_create_owner_identity(home=tmp_path)
    _reg(tmp_path, pk, "workstation-b", _cert(owner, pk, "workstation-b"), admin=True)
    ob = NetOutboxDB(home=tmp_path)
    ob.claim_remote_job(job_id="orph-1", sender_pubkey=pk, sender_name="Phone", question="Hi")
    ob.update_remote_job("orph-1", "working")
    assert runtime.SykeNetRuntime(user_id="t", home=tmp_path)._recover_orphaned_remote_asks() == 1
    assert ob.get_remote_job("orph-1")["status"] == "failed"
    assert any(r["target_pubkey"] == pk for r in ob.pending_outbox())

    with pytest.raises(ask_remote.RemotePeerError) as cyc:
        ask_remote.send_remote_peer_ask(
            peer_needle="workstation-b",
            question="Loop",
            user_id="t",
            home=tmp_path,
            hop_count_override=1,
            visited_pubkeys=[pk],
            allow_ipc_fallback=False,
        )
    assert cyc.value.code == "HOP_CYCLE_BLOCKED"


def test_mixed_timestamp_watermark_outbound_locks_and_task_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = sqlite3.connect(str(tmp_path / "wm.db"))
    conn.execute("CREATE TABLE memories (id TEXT, content TEXT, created_at TEXT, updated_at TEXT)")
    db = type("_DB", (), {"conn": conn})()
    conn.execute(
        "INSERT INTO memories VALUES ('1','ISO','2026-12-17T15:11:11+00:00','2026-12-17T15:11:11+00:00')"
    )
    conn.commit()
    wm1, _ = runtime.compute_local_evidence_watermark(db, "u1")
    conn.execute(
        "INSERT INTO memories VALUES ('2','SQLite','2026-12-17 21:56:09','2026-12-17 21:56:09')"
    )
    conn.commit()
    wm2, s2 = runtime.compute_local_evidence_watermark(db, "u1")
    assert wm2 != wm1 and s2.index("SQLite") < s2.index("ISO")
    conn.execute(
        "INSERT INTO memories VALUES ('3','TZ','2026-12-17T15:00:00-08:00','2026-12-17T15:00:00-08:00')"
    )
    conn.commit()
    wm3, s3 = runtime.compute_local_evidence_watermark(db, "u1")
    assert wm3 != wm2 and s3.index("TZ") < s3.index("SQLite")
    assert runtime.compute_local_evidence_watermark(db, "u1") == (wm3, s3)
    conn.close()

    # Outbound job target/direction/terminal locks
    ob = NetOutboxDB(home=tmp_path)
    pa, pb = "a" * 64, "b" * 64
    ob.create_outbound_job(job_id="o1", target_pubkey=pa, target_name="pa", question="Q")
    ob.claim_remote_job(job_id="i1", sender_pubkey=pa, sender_name="pa", question="I")
    assert (
        ob.record_outbound_job_update("o1", status="working", status_message="x", sender_pubkey=pb)
        is None
    )
    assert ob.record_outbound_job_result("o1", ok=True, answer="x", sender_pubkey=pb) is False
    assert ob.record_outbound_job_result("i1", ok=True, answer="x", sender_pubkey=pa) is False
    assert ob.record_outbound_job_result("o1", ok=True, answer="Real", sender_pubkey=pa) is True
    assert ob.record_outbound_job_result("o1", ok=False, error="Late", sender_pubkey=pa) is False

    # task/cancel auth (3rd peer rejected; authorized aborts & emits 1 canceled result)
    mesh = _setup_mesh(tmp_path, ("client", "other"))
    hh, hd = mesh["home"], mesh["dev"]
    cl, oth = mesh["peers"]["client"], mesh["peers"]["other"]
    started, aborted = threading.Event(), threading.Event()

    def _ask(**kw: Any) -> dict[str, Any]:
        kw["on_runtime_ready"](type("_Rt", (), {"abort": lambda _s: aborted.set()})())
        started.set()
        kw["cancel_event"].wait(timeout=5.0)
        kw["on_runtime_ready"](None)
        return {"ok": False, "canceled": True, "error": "Canceled", "metadata": {"canceled": True}}

    monkeypatch.setattr("syke.net.sync._run_local_sidekick_ask", _ask)
    env = _ask_env(cl["dev"].pubkey_hex, "client", "rc-1", "Search", "thr-c")
    t = threading.Thread(
        target=sync.execute_remote_ask_job, kwargs={"validated": env, "home": hh}, daemon=True
    )
    t.start()
    assert started.wait(timeout=3.0)

    gw_bad, _ = _wrap(oth["dev"], hd.pubkey_hex, oth["cert"], "task/cancel", {"id": "rc-1"})
    assert (
        sync.process_gift_wrap_batch([gw_bad], home=hh, handle_remote_asks=True).asks_canceled == 0
        and not aborted.is_set()
    )
    gw_ok, _ = _wrap(
        cl["dev"], hd.pubkey_hex, cl["cert"], "task/cancel", {"params": {"id": "rc-1"}}
    )
    assert (
        sync.process_gift_wrap_batch([gw_ok], home=hh, handle_remote_asks=True).asks_canceled == 1
    )
    assert aborted.wait(timeout=2.0)
    t.join(timeout=3.0)
    res = [e["payload"] for e in _envelopes(cl["dev"].keys, hh, "task/result")]
    assert len(res) == 1 and res[0]["state"] == "canceled"

    # Pending cancels: req_id, multi-sender isolation, outbound direction refusal, cap=256
    assert sync._extract_cancel_task_id({"req_id": "flat-7"}) == "flat-7"
    opk = mesh["owner"].pubkey_hex
    with sync._ACTIVE_REMOTE_ASKS_LOCK:
        sync._PENDING_CANCELS.clear()
    assert sync.cancel_remote_ask_job(
        "p1", requester_pubkey=cl["dev"].pubkey_hex, owner_pubkey=opk, home=hh
    )
    assert sync.cancel_remote_ask_job(
        "p1", requester_pubkey=oth["dev"].pubkey_hex, owner_pubkey=opk, home=hh
    )
    with sync._ACTIVE_REMOTE_ASKS_LOCK:
        assert {cl["dev"].pubkey_hex.lower(), oth["dev"].pubkey_hex.lower()} <= set(
            sync._PENDING_CANCELS["p1"]
        )
    NetOutboxDB(home=hh).create_outbound_job(
        job_id="oc", target_pubkey=oth["dev"].pubkey_hex, target_name="o", question="Q"
    )
    assert (
        sync.cancel_remote_ask_job("oc", requester_pubkey=opk, owner_pubkey=opk, home=hh) is False
    )
    with sync._ACTIVE_REMOTE_ASKS_LOCK:
        sync._PENDING_CANCELS.clear()
        base = time.monotonic()
        for i in range(300):
            sync._record_pending_cancel_locked(f"f-{i}", "a" * 64, base + i * 0.001)
        assert sum(len(v) for v in sync._PENDING_CANCELS.values()) == 256
        assert "f-0" not in sync._PENDING_CANCELS and "f-299" in sync._PENDING_CANCELS
        sync._PENDING_CANCELS.clear()


def test_outbox_migration_monotonic_streaming_thread_sync_and_steer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    nd = tmp_path / "mig/.syke/network"
    nd.mkdir(parents=True)
    c = sqlite3.connect(str(nd / "outbox.sqlite"))
    c.execute(
        "CREATE TABLE remote_jobs (job_id TEXT PRIMARY KEY, sender_pubkey TEXT NOT NULL, sender_name TEXT NOT NULL, "
        "question TEXT NOT NULL, status TEXT NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, "
        "error TEXT NOT NULL DEFAULT '', direction TEXT NOT NULL DEFAULT 'inbound', target_pubkey TEXT NOT NULL DEFAULT '', "
        "target_name TEXT NOT NULL DEFAULT '', status_message TEXT NOT NULL DEFAULT '', answer TEXT NOT NULL DEFAULT '', "
        "metadata_json TEXT NOT NULL DEFAULT '{}', expires_at INTEGER NOT NULL DEFAULT 0)"
    )
    c.commit()
    c.close()

    ob = NetOutboxDB(home=tmp_path / "mig")
    NetOutboxDB(home=tmp_path / "mig")
    pk, bad = "a" * 64, "b" * 64
    ob.create_outbound_job(job_id="s1", target_pubkey=pk, target_name="b", question="S")
    u = lambda **kw: ob.record_outbound_job_update("s1", status="working", **kw)  # noqa: E731
    assert u(seq=1, partial_text="x", sender_pubkey=bad) is None
    assert (
        u(seq=2, offset=0, delta="Hi ", partial_text="Hi ", sender_pubkey=pk)["partial_text"]
        == "Hi "
    )
    assert (
        u(seq=3, offset=3, delta="all", partial_text="Hi all", sender_pubkey=pk)["partial_text"]
        == "Hi all"
    )
    assert u(seq=2, offset=0, delta="NO", partial_text="NO", sender_pubkey=pk) is None
    assert (
        u(seq=5, offset=11, delta="!", partial_text="Hi all mid!", sender_pubkey=pk)["partial_text"]
        == "Hi all mid!"
    )
    assert ob.record_outbound_job_result("s1", ok=True, answer="Done", sender_pubkey=pk) is True
    assert u(seq=6, partial_text="Late", sender_pubkey=pk) is None

    mesh = _setup_mesh(tmp_path, ("phone",))
    hh, hd, ph = mesh["home"], mesh["dev"], mesh["peers"]["phone"]
    tm = ThreadManager(tmp_path / "threads.sqlite")
    sync.set_thread_manager(tm)
    vault = tmp_path / "vault"
    vault.mkdir()
    add_space("vault", [str(vault)], name="Vault", local_only=True, home=hh)
    tm.create_thread(thread_id="t-pub", title="Pub", session_file="/secret/sess.jsonl")
    tm.append_message("t-pub", role="user", text="Hi")
    tm.create_thread(thread_id="t-vt", title="Vault", space_id="vault")
    tm.append_message("t-vt", role="user", text="VAULT_SECRET")

    gw_s, _ = _wrap(
        ph["dev"],
        hd.pubkey_hex,
        ph["cert"],
        "thread/sync_req",
        protocol.build_thread_sync_req(thread_id="t-pub", sync_id="sp"),
    )
    assert (
        sync.process_gift_wrap_batch([gw_s], home=hh, handle_remote_asks=False).asks_deferred == 1
    )
    assert (
        sync.process_gift_wrap_batch([gw_s], home=hh, handle_remote_asks=True).thread_syncs_answered
        == 1
    )
    gw_vs, _ = _wrap(
        ph["dev"],
        hd.pubkey_hex,
        ph["cert"],
        "thread/sync_req",
        protocol.build_thread_sync_req(thread_id="t-vt", sync_id="sv"),
    )
    assert (
        sync.process_gift_wrap_batch(
            [gw_vs], home=hh, handle_remote_asks=True
        ).thread_syncs_answered
        == 1
    )

    by_id = {
        e["payload"].get("sync_id"): e["payload"]
        for e in _envelopes(ph["dev"].keys, hh, "thread/sync_res")
    }
    assert [t["id"] for t in by_id["sp"]["threads"]] == [
        "t-pub"
    ] and "secret/sess.jsonl" not in json.dumps(by_id["sp"])
    assert by_id["sv"]["ok"] is False and by_id["sv"]["messages"] == []

    # Live task/steer + early_steer buffering & refuse after detach
    started, release, steered = threading.Event(), threading.Event(), []

    class _Rt:
        is_alive = True

        def steer(self, m: str, timeout: float = 5.0) -> None:
            steered.append(("steer", m))

        def follow_up(self, m: str, timeout: float = 5.0) -> None:
            steered.append(("follow_up", m))

        def abort(self) -> None:
            release.set()

    def _ask(**kw: Any) -> dict[str, Any]:
        kw["on_runtime_ready"](_Rt())
        started.set()
        release.wait(timeout=5.0)
        kw["on_runtime_ready"](None)
        return {"ok": True, "answer": "OK", "metadata": {}}

    monkeypatch.setattr("syke.net.sync._run_local_sidekick_ask", _ask)
    env_st = _ask_env(ph["dev"].pubkey_hex, "phone", "st-1", "Logs", "thr-st")
    t = threading.Thread(
        target=sync.execute_remote_ask_job, kwargs={"validated": env_st, "home": hh}, daemon=True
    )
    t.start()
    assert started.wait(timeout=3.0)

    sp = protocol.build_a2a_task_steer(context_id="thr-st", task_id="st-1", message="Today")
    gw_st, _ = _wrap(ph["dev"], hd.pubkey_hex, ph["cert"], "task/steer", sp)
    assert sync.process_gift_wrap_batch([gw_st], home=hh, handle_remote_asks=True).asks_steered == 1
    assert steered == [("steer", "Today")]

    tm.begin_active_turn("t-vt", msg_id="mv", cancel_event=threading.Event())
    tm.attach_active_runtime("t-vt", _Rt())
    gw_vst, _ = _wrap(
        ph["dev"],
        hd.pubkey_hex,
        ph["cert"],
        "task/steer",
        protocol.build_a2a_task_steer(context_id="t-vt", message="Leak"),
    )
    assert (
        sync.process_gift_wrap_batch([gw_vst], home=hh, handle_remote_asks=True).asks_steered == 0
    )
    tm.end_active_turn("t-vt")
    release.set()
    t.join(timeout=3.0)

    tm.create_thread(thread_id="t-early", title="Early")
    tm.begin_active_turn("t-early", msg_id="m1", cancel_event=threading.Event())
    assert tm.steer_active_turn("t-early", "First", mode="steer") is True
    assert tm.steer_active_turn("t-early", "Second", mode="follow_up") is True
    steered.clear()
    tm.attach_active_runtime("t-early", _Rt())
    assert steered == [("steer", "First"), ("follow_up", "Second")]
    tm.attach_active_runtime("t-early", None)
    assert tm.steer_active_turn("t-early", "Late", mode="steer") is False
    tm.end_active_turn("t-early", msg_id="m1")


def test_nip59_control_action_hop_revoked_local_only_deferral_and_secret_redaction(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    assert {"control/action", "control/result"} <= protocol.VALID_V2_TYPES
    mesh = _setup_mesh(tmp_path, ("phone",))
    opk, hh, hd, ph = mesh["owner"].pubkey_hex, mesh["home"], mesh["dev"], mesh["peers"]["phone"]
    p0 = {"proposal_id": "p1", "decision": "approve"}
    valid = protocol.build_envelope(
        msg_type="control/action", payload=p0, device_cert=ph["cert"], hop_count=1
    )
    assert _val(ph["dev"].pubkey_hex, valid, opk).msg_type == "control/action"

    bad_cases = (
        ({**valid, "id": "h0", "hop_count": 0}, "hop_count"),
        (
            protocol.build_envelope(
                msg_type="control/action", payload=p0, device_cert=ph["cert"], hop_count=2
            ),
            "multi-hop",
        ),
        (
            protocol.build_envelope(
                msg_type="control/action",
                payload=p0,
                device_cert=ph["cert"],
                hop_count=1,
                visited_pubkeys=["f" * 64],
            ),
            "forwarded",
        ),
    )
    for bad_env, match in bad_cases:
        with pytest.raises(protocol.EnvelopeValidationError, match=match):
            _val(ph["dev"].pubkey_hex, bad_env, opk)
    with pytest.raises(protocol.EnvelopeValidationError, match="revoked"):
        _val(ph["dev"].pubkey_hex, valid, opk, rev={ph["dev"].pubkey_hex})

    vault = hh / "vault"
    vault.mkdir()
    add_space("vault", [str(vault)], name="Vault", local_only=True, home=hh)
    tm = ThreadManager(hh / ".syke/control/threads.sqlite")
    sync.set_thread_manager(tm)
    tm.create_thread(thread_id="t_sh", title="Shared")
    tm.create_thread(thread_id="t_vt", title="Vault", space_id="vault")
    p_sh = tm.create_proposal("t_sh", "switch_model", "Switch", {"provider": "openai"})
    p_vt = tm.create_proposal("t_vt", "switch_model", "Vault", {"provider": "openai"})

    calls: list[dict[str, Any]] = []

    def _approve(pid: str, *, api_key=None, oauth_code=None, on_result_cb=None):
        calls.append({"pid": pid, "api_key": api_key})
        done = tm.update_proposal(pid, status="applied", result_message="Done")
        if on_result_cb and done:
            on_result_cb(done)
        return 202, {"ok": True, "proposal": done}

    sync.set_runtime_control_handlers(
        approve=_approve,
        reject=lambda _p: (200, {"ok": True}),
        oauth_input=lambda _p, _v: (200, {"ok": True}),
    )

    vp = {"proposal_id": p_vt["id"], "decision": "approve", "api_key": "sk-vault-sec"}
    gw_v, _ = _wrap(ph["dev"], hd.pubkey_hex, ph["cert"], "control/action", vp, hop_count=1)
    with caplog.at_level(logging.DEBUG, logger="syke.net.sync"):
        assert (
            sync.process_gift_wrap_batch([gw_v], home=hh, thread_manager=tm).control_actions_handled
            == 0
        )
    assert calls == [] and "sk-vault-sec" not in caplog.text
    ob = NetOutboxDB(home=hh)
    vres = _envelopes(ph["dev"].keys, hh, "control/result")[0]
    assert vres["payload"]["status"] == 403 and "sk-vault-sec" not in json.dumps(vres)
    ob.mark_sent(ob.pending_outbox()[0]["id"])

    sp = {"proposal_id": p_sh["id"], "decision": "approve", "api_key": "sk-live-sec"}
    gw_ok, _ = _wrap(ph["dev"], hd.pubkey_hex, ph["cert"], "control/action", sp, hop_count=1)
    assert (
        sync.process_gift_wrap_batch(
            [gw_ok], home=hh, handle_remote_asks=False, thread_manager=tm
        ).asks_deferred
        == 1
    )
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="syke.net.sync"):
        assert (
            sync.process_gift_wrap_batch(
                [gw_ok], home=hh, handle_remote_asks=True, thread_manager=tm
            ).control_actions_handled
            == 1
        )
    assert len(calls) == 1 and "sk-live-sec" not in caplog.text
    assert all("sk-live-sec" not in json.dumps(e) for e in _envelopes(ph["dev"].keys, hh))


def test_remote_subscribers_cap16_push_walls_and_colliding_peer_names(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_threads.sqlite"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', space_id TEXT NOT NULL DEFAULT '', "
        "session_file TEXT NOT NULL DEFAULT '', target_kind TEXT NOT NULL DEFAULT 'local', target_peer TEXT NOT NULL DEFAULT '', "
        "status TEXT NOT NULL DEFAULT 'idle', created_at REAL NOT NULL, updated_at REAL NOT NULL, "
        "last_preview TEXT NOT NULL DEFAULT '', archived INTEGER NOT NULL DEFAULT 0)"
    )
    conn.execute(
        "INSERT INTO threads (id, title, created_at, updated_at) VALUES ('t1','Chat',1.0,1.0)"
    )
    conn.commit()
    conn.close()

    tm = ThreadManager(db_path)
    ThreadManager(db_path)
    for i in range(20):
        tm.record_remote_subscriber("t1", f"{i:064x}")
    subs = ThreadManager(db_path).get_remote_subscribers("t1")
    assert len(subs) == 16 and subs[0] == f"{4:064x}" and subs[-1] == f"{19:064x}"

    mesh = _setup_mesh(tmp_path, ("phone_a", "phone_b"))
    hh = mesh["home"]
    pa, pb = mesh["peers"]["phone_a"]["dev"].pubkey_hex, mesh["peers"]["phone_b"]["dev"].pubkey_hex
    vault = tmp_path / "v_push"
    vault.mkdir()
    add_space("vault", [str(vault)], name="Vault", local_only=True, home=hh)
    tm2 = ThreadManager(tmp_path / "push.sqlite")
    tm2.create_thread(thread_id="t-pub", title="Pub")
    tm2.create_thread(thread_id="t-vt", title="Vault", space_id="vault")
    tm2.record_remote_subscriber("t-vt", pa)
    assert sync.push_thread_sync_to_remotes("t-vt", home=hh, thread_manager=tm2) == 0

    for sub in (pa, pb, "f" * 64):
        tm2.record_remote_subscriber("t-pub", sub)
    devices.revoke_device(pb, home=hh)
    assert sync.push_thread_sync_to_remotes("t-pub", home=hh, thread_manager=tm2) == 1
    rows = NetOutboxDB(home=hh).pending_outbox()
    assert len(rows) == 1 and rows[0]["target_pubkey"].lower() == pa.lower()

    # Colliding peer name dedupe on register + ambiguous revoke / resolve refusal
    dh = tmp_path / "dedupe"
    devices.ensure_owner_host_initialized(home=dh)
    owner = keys.load_or_create_owner_identity(home=dh)
    pk1, pk2, pk3 = "1" * 64, "2" * 64, "3" * 64
    for pk in (pk1, pk2, pk3):
        _reg(dh, pk, "Browser", _cert(owner, pk, "Browser", "iOS"), os_name="iOS")
    peers = devices.load_devices_state(home=dh)["peers"]
    assert (peers[pk1]["name"], peers[pk2]["name"], peers[pk3]["name"]) == (
        "Browser",
        "Browser 2",
        "Browser 3",
    )
    _reg(dh, pk1, "Browser", _cert(owner, pk1, "Browser", "iOS"), os_name="iOS")
    assert devices.load_devices_state(home=dh)["peers"][pk1]["name"] == "Browser"
    assert devices.revoke_device(pk1[:12], home=dh)[0] == pk1

    pka, pkb = "aa1111111111" + ("1" * 52), "bb2222222222" + ("2" * 52)
    st = devices.load_devices_state(home=dh)
    st["peers"] = {
        pk: {
            "pubkey": pk,
            "name": "workstation",
            "os": "Linux",
            "role": "own_device",
            "cert_json": _cert(owner, pk, "workstation", "Linux"),
        }
        for pk in (pka, pkb)
    }
    devices.save_devices_state(st, home=dh)
    with pytest.raises(ValueError, match=pka[:12]):
        devices.revoke_device("workstation", home=dh)
    with pytest.raises(ask_remote.RemotePeerError) as exc:
        ask_remote.resolve_peer_target("workstation", home=dh, require_ask_capability=True)
    assert exc.value.code == "PEER_AMBIGUOUS" and exc.value.allowed_values == [pka[:12], pkb[:12]]
    assert (
        ask_remote.resolve_peer_target(pkb[:12], home=dh, require_ask_capability=True).pubkey == pkb
    )
    assert devices.revoke_device(pka[:12], home=dh)[0] == pka
