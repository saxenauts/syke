"""Phase 2 & 3 tests: device certs, validate-on-dequeue, roots, 2-machine pairing, and sync."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest
from click.testing import CliRunner
from nostr_sdk import LocalRelay, uniffi_set_event_loop

from syke.entrypoint import cli
from syke.net.devices import (
    ensure_owner_host_initialized,
    load_devices_state,
    load_or_create_device_identity,
    revoke_device,
    sign_device_cert,
    verify_device_cert,
)
from syke.net.keys import load_or_create_owner_identity
from syke.net.outbox import NetOutboxDB
from syke.net.pairing import (
    PairingInvite,
    compute_safety_code,
    create_pairing_invite,
    host_wait_and_approve,
    joiner_request_and_finish,
)
from syke.net.peer_state import PeerStateDB
from syke.net.protocol import (
    EnvelopeValidationError,
    build_envelope,
    unwrap_gift_wrap,
    validate_envelope_on_dequeue,
    wrap_envelope,
)
from syke.net.sync import queue_envelope_to_peers, sync_once


def test_device_cert_sign_verify_and_revocation(tmp_path: Path) -> None:
    home_a = tmp_path / "desktop_a"
    home_b = tmp_path / "laptop_b"
    owner = load_or_create_owner_identity(home=home_a)
    dev_b = load_or_create_device_identity(home=home_b, device_name="laptop-b")

    cert = sign_device_cert(
        owner,
        device_pubkey_hex=dev_b.pubkey_hex,
        device_name="laptop-b",
        device_os="Darwin",
    )
    claims = verify_device_cert(
        cert,
        expected_owner_hex=owner.pubkey_hex,
        expected_device_hex=dev_b.pubkey_hex,
    )
    assert claims["device_name"] == "laptop-b"
    assert claims["role"] == "own_device"

    # Revoked device must be rejected even with a previously valid cert
    with pytest.raises(ValueError, match="revoked"):
        verify_device_cert(
            cert,
            expected_owner_hex=owner.pubkey_hex,
            expected_device_hex=dev_b.pubkey_hex,
            revoked_pubkeys={dev_b.pubkey_hex},
        )


def test_validate_envelope_blocks_replay_expiry_revoked_and_hop_loops(tmp_path: Path) -> None:
    home_a = tmp_path / "a"
    home_b = tmp_path / "b"
    owner = load_or_create_owner_identity(home=home_a)
    dev_b = load_or_create_device_identity(home=home_b, device_name="laptop-b")
    dev_a = load_or_create_device_identity(home=home_a, device_name="desktop-a")
    cert_b = sign_device_cert(
        owner, device_pubkey_hex=dev_b.pubkey_hex, device_name="laptop-b", device_os="Darwin"
    )

    # 1. Valid NIP-59 gift wrap roundtrip passes
    env = build_envelope(
        msg_type="page_card",
        payload={"title": "Test Plan", "sha256": "a" * 64},
        device_cert=cert_b,
        ttl_s=3600,
    )
    gw = wrap_envelope(dev_b.keys, dev_a.pubkey_hex, env)
    sender_pk, raw_env = unwrap_gift_wrap(dev_a.keys, gw)
    seen: set[str] = set()
    v = validate_envelope_on_dequeue(
        sender_pubkey_hex=sender_pk,
        raw_envelope=raw_env,
        expected_owner_hex=owner.pubkey_hex,
        revoked_pubkeys=set(),
        seen_ids=seen,
    )
    assert v.sender_name == "laptop-b"
    assert v.payload["title"] == "Test Plan"
    seen.add(v.envelope_id)

    # 2. Replay rejected
    with pytest.raises(EnvelopeValidationError, match="Replay"):
        validate_envelope_on_dequeue(
            sender_pubkey_hex=sender_pk,
            raw_envelope=raw_env,
            expected_owner_hex=owner.pubkey_hex,
            revoked_pubkeys=set(),
            seen_ids=seen,
        )

    # 3. Stale sleep replay rejected (expired TTL)
    stale_env = build_envelope(
        msg_type="page_card",
        payload={"title": "Old"},
        device_cert=cert_b,
        ttl_s=60,
        sent_at=int(time.time()) - 500,
    )
    with pytest.raises(EnvelopeValidationError, match="expired"):
        validate_envelope_on_dequeue(
            sender_pubkey_hex=dev_b.pubkey_hex,
            raw_envelope=stale_env,
            expected_owner_hex=owner.pubkey_hex,
            revoked_pubkeys=set(),
            seen_ids=set(),
        )

    # 4. Revoked sender rejected
    fresh_env = build_envelope(
        msg_type="page_card",
        payload={"title": "From stolen laptop"},
        device_cert=cert_b,
        ttl_s=3600,
    )
    with pytest.raises(EnvelopeValidationError, match="revoked"):
        validate_envelope_on_dequeue(
            sender_pubkey_hex=dev_b.pubkey_hex,
            raw_envelope=fresh_env,
            expected_owner_hex=owner.pubkey_hex,
            revoked_pubkeys={dev_b.pubkey_hex},
            seen_ids=set(),
        )

    # 5. Infinite agent ping-pong blocked (hop_count > 2)
    loop_env = build_envelope(
        msg_type="remote_ask",
        payload={"question": "ping"},
        device_cert=cert_b,
        ttl_s=3600,
        hop_count=3,
    )
    with pytest.raises(EnvelopeValidationError, match="hop_count"):
        validate_envelope_on_dequeue(
            sender_pubkey_hex=dev_b.pubkey_hex,
            raw_envelope=loop_env,
            expected_owner_hex=owner.pubkey_hex,
            revoked_pubkeys=set(),
            seen_ids=set(),
        )


def test_two_machine_live_pairing_sleep_sync_and_revoke(tmp_path: Path) -> None:
    """Full end-to-end 2-machine pairing (SAS match) + sleep-safe NIP-59 sync over LocalRelay."""
    home_a = tmp_path / "machine_a"
    home_b = tmp_path / "machine_b"

    async def _run() -> None:
        uniffi_set_event_loop(asyncio.get_running_loop())
        relay = LocalRelay()
        await relay.run()
        relay_ws = str(await relay.url())
        try:
            invite = create_pairing_invite(home=home_a, relay_ws_override=relay_ws, ttl_seconds=60)
            encoded = invite.encode()
            decoded = PairingInvite.decode(encoded)
            assert decoded.nonce == invite.nonce

            seen_sas: list[str] = []

            def confirm_a(name: str, _os: str, sas: str) -> bool:
                seen_sas.append(f"A:{name}:{sas}")
                return True

            def confirm_b(host_name: str, sas: str) -> bool:
                seen_sas.append(f"B:{host_name}:{sas}")
                return True

            # Pair Machine A <-> Machine B over LocalRelay (host subscribes first, joiner joins 0.3s later)
            async def _delayed_join():
                await asyncio.sleep(0.35)
                return await joiner_request_and_finish(
                    decoded,
                    confirm_callback=confirm_b,
                    home=home_b,
                    device_name="laptop-b-test",
                    poll_interval_s=0.15,
                )

            host_res, join_res = await asyncio.gather(
                host_wait_and_approve(
                    invite,
                    confirm_callback=confirm_a,
                    home=home_a,
                    poll_interval_s=0.15,
                ),
                _delayed_join(),
            )
            assert host_res["safety_code"] == join_res["safety_code"]
            assert host_res["paired_name"] == "laptop-b-test"

            # Sleep-safe sync: Machine A pushes an encrypted page_card while Machine B is asleep
            queued = queue_envelope_to_peers(
                msg_type="page_card",
                payload={
                    "card_id": "abc123",
                    "title": "Two-Flows Plan",
                    "source_machine": "desktop-a",
                    "source_ref": "desktop-a://index.html",
                    "sha256": "f" * 64,
                    "relay_url": "https://relay.mysyke.com",
                    "key_b64url": "testkey123",
                    "cached": True,
                    "expires_at": int(time.time()) + 86400,
                },
                home=home_a,
            )
            assert len(queued) == 1

            rep_a = await sync_once(home=home_a, relay_urls_override=[relay_ws])
            assert rep_a.outbox_sent == 1

            # Machine B wakes up later and catches up cleanly!
            rep_b = await sync_once(home=home_b, relay_urls_override=[relay_ws])
            assert rep_b.applied == 1
            assert rep_b.cards_synced == 1
            cards_b = NetOutboxDB(home=home_b).list_cards(include_keys=True)
            assert len(cards_b) == 1
            assert cards_b[0]["title"] == "Two-Flows Plan"
            assert cards_b[0]["key_b64url"] == "testkey123"

            # Revoke Machine B on Machine A
            revoked_pk, state_a = revoke_device("laptop-b-test", home=home_a)
            assert revoked_pk in state_a["revoked"]
            assert "laptop-b-test" not in json.dumps(state_a["peers"])
        finally:
            relay.shutdown()

    asyncio.run(_run())


def test_cli_trust_command_shows_honest_defaults() -> None:
    runner = CliRunner()
    res = runner.invoke(cli, ["trust", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["network_sync_active"] is False
    assert data["sleeping_device_transmits_bytes"] == 0
    assert data["peer_notes_cached"] == 0
    assert "llm_provider_egress" in data
    # Plain English human output also succeeds cleanly
    res_txt = runner.invoke(cli, ["trust"])
    assert res_txt.exit_code == 0
    assert "SYKE TRUST & NETWORK BOUNDARY" in res_txt.output
    assert "0 bytes transmitted while asleep" in res_txt.output


def test_safety_code_deterministic_format() -> None:
    c1 = compute_safety_code("a" * 64, "b" * 64, "nonce123")
    c2 = compute_safety_code("A" * 64, "B" * 64, "nonce123")
    assert c1 == c2
    assert len(c1) == 7 and c1[3] == "-"
    # Ensure owner initialization is idempotent
    assert isinstance(load_devices_state(), dict)
    state = ensure_owner_host_initialized()
    assert state["is_owner_host"] is True


def test_paired_joiner_uses_device_key_even_with_stale_owner_nsec(tmp_path: Path) -> None:
    from syke.net.devices import load_or_create_device_identity, save_devices_state
    from syke.net.keys import load_active_upload_identity, load_or_create_owner_identity

    stale_owner = load_or_create_owner_identity(home=tmp_path)
    device = load_or_create_device_identity(home=tmp_path)
    save_devices_state(
        {
            "owner_pubkey": "f" * 64,
            "is_owner_host": False,
            "this_device": {"pubkey": device.pubkey_hex, "name": "laptop-b", "os": "Darwin"},
            "peers": {},
            "revoked": {},
        },
        home=tmp_path,
    )

    active = load_active_upload_identity(home=tmp_path)
    assert active.pubkey_hex == device.pubkey_hex
    assert active.pubkey_hex != stale_owner.pubkey_hex


def test_backfill_cards_dedupes_and_skips_expired(tmp_path: Path) -> None:
    from nostr_sdk import Keys

    from syke.net.devices import register_paired_peer, sign_device_cert
    from syke.net.keys import load_or_create_owner_identity
    from syke.net.sync import backfill_cards_to_peers
    from syke.pages.store import upsert_pin

    ensure_owner_host_initialized(home=tmp_path)
    owner = load_or_create_owner_identity(home=tmp_path)
    peer_keys = Keys.generate()
    peer_pk = peer_keys.public_key().to_hex()
    cert = sign_device_cert(owner, device_pubkey_hex=peer_pk, device_name="ipad", device_os="iPad")
    register_paired_peer(
        peer_pubkey=peer_pk,
        peer_name="ipad",
        peer_os="iPad",
        cert_json=cert,
        home=tmp_path,
    )

    now = int(time.time())
    # 1 active local pin + 1 expired local pin
    upsert_pin(
        {
            "id": "p1",
            "title": "Active Architecture",
            "source_path": "/tmp/arch.html",
            "source_machine": "desktop-a",
            "sha256": "1" * 64,
            "relay_url": "https://relay.mysyke.com",
            "key_b64url": "k1",
            "expires_at": now + 3600,
        },
        home=tmp_path,
    )
    upsert_pin(
        {
            "id": "p_old",
            "title": "Expired Page",
            "source_path": "/tmp/old.html",
            "source_machine": "desktop-a",
            "sha256": "2" * 64,
            "relay_url": "https://relay.mysyke.com",
            "key_b64url": "k2",
            "expires_at": now - 60,
        },
        home=tmp_path,
    )
    # 1 synced card from laptop-b + 1 duplicate sha of p1
    outbox = NetOutboxDB(home=tmp_path)
    outbox.upsert_card(
        {
            "card_id": "c_laptop_b",
            "title": "Laptop Flow",
            "source_machine": "laptop-b",
            "source_ref": "laptop-b://flow.html",
            "sha256": "3" * 64,
            "relay_url": "https://relay.mysyke.com",
            "key_b64url": "k3",
            "cached": True,
            "expires_at": now + 3600,
        }
    )
    outbox.upsert_card(
        {
            "card_id": "dup",
            "title": "Dup Architecture",
            "source_machine": "laptop-b",
            "source_ref": "laptop-b://arch.html",
            "sha256": "1" * 64,
            "relay_url": "https://relay.mysyke.com",
            "key_b64url": "k1",
            "cached": True,
            "expires_at": now + 3600,
        }
    )

    queued = backfill_cards_to_peers(target_pubkeys=[peer_pk], home=tmp_path)
    assert queued == 2
    assert len(outbox.pending_outbox()) == 2


def test_incoming_peer_note_is_partitioned_from_control_dir(tmp_path: Path) -> None:
    """INV-1: Incoming peer notes go strictly to peer_state.sqlite + mesh/peers/*.md, never control/."""
    ps = PeerStateDB(home=tmp_path)
    inserted = ps.store_peer_note(
        note_id="note-1",
        peer_pubkey="a" * 64,
        peer_name="laptop-b",
        summary="Laptop-B finished DNS rollout",
        topic="infra",
        origin_device="a" * 64,
    )
    assert inserted is True
    notes = ps.list_peer_notes()
    assert len(notes) == 1
    assert notes[0]["summary"] == "Laptop-B finished DNS rollout"
    md_path = tmp_path / ".syke" / "mesh" / "peers" / "laptop-b.md"
    assert md_path.is_file()
    assert "Laptop-B finished DNS rollout" in md_path.read_text(encoding="utf-8")
    assert not (tmp_path / ".syke" / "control").exists()
