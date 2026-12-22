"""Zero-SSH, 6-digit safety code (SAS) device pairing with optional machine-to-machine co-admin."""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nostr_sdk import EventBuilder, Kind, Nip44Version, PublicKey, Tag, nip44_decrypt, nip44_encrypt

from syke.net.crypto import b64url_decode, b64url_encode
from syke.net.devices import (
    active_peer_pubkeys,
    apply_verified_roster,
    build_allowlist_update_event,
    build_roster_event,
    ensure_owner_host_initialized,
    load_devices_state,
    load_or_create_device_identity,
    register_paired_peer,
    save_devices_state,
    sign_device_cert,
    verify_device_cert,
    verify_roster_event,
)
from syke.net.keys import (
    NetworkConfig,
    archive_orphan_owner_key,
    install_coadmin_owner_key,
    load_network_config,
    load_or_create_owner_identity,
    save_network_config,
)
from syke.net.relay_ws import RelayClient

PAIR_EVENT_KIND = 21059
INVITE_PREFIX = "sp2_"
INVITE_TTL_SECONDS = 300
DEFAULT_RELAY_WS = "wss://relay.mysyke.com"
DEFAULT_RELAY_HTTP = "https://relay.mysyke.com"
_NON_ADMIN_OS_MARKERS = frozenset({"browser", "ipad", "iphone", "ios", "android", "macintel"})
_FLAG_SAME_HOST = 0x01
_FLAG_DEFAULT_RELAY = 0x02
_FLAG_ALLOW_COADMIN = 0x04


@dataclass(frozen=True)
class PairingInvite:
    owner_pubkey: str
    host_pubkey: str
    host_name: str
    relay_ws: str
    relay_http: str
    nonce: str
    expires_at: int
    allow_coadmin: bool = False

    def encode(self) -> str:
        """Encode invite into compact binary v2 (`sp2_...`) for small, instant-scan QR codes."""
        owner_b = bytes.fromhex(self.owner_pubkey.strip())
        host_b = bytes.fromhex(self.host_pubkey.strip())
        nonce_b = bytes.fromhex(self.nonce.strip())
        if len(owner_b) != 32 or len(host_b) != 32 or len(nonce_b) != 8:
            raise ValueError("Invite pubkeys must be 32 bytes and nonce must be 8 bytes")

        same_host = owner_b == host_b
        default_relay = (
            self.relay_ws.rstrip("/") == DEFAULT_RELAY_WS
            and self.relay_http.rstrip("/") == DEFAULT_RELAY_HTTP
        )
        flags = (
            (_FLAG_SAME_HOST if same_host else 0)
            | (_FLAG_DEFAULT_RELAY if default_relay else 0)
            | (_FLAG_ALLOW_COADMIN if self.allow_coadmin else 0)
        )
        name_b = self.host_name.encode("utf-8")[:64]
        out = bytearray()
        out.append(2)
        out.append(flags)
        out.extend(struct.pack(">I", int(self.expires_at)))
        out.extend(nonce_b)
        out.extend(owner_b)
        if not same_host:
            out.extend(host_b)
        out.append(len(name_b))
        out.extend(name_b)
        if not default_relay:
            ws_b = self.relay_ws.encode("utf-8")[:255]
            http_b = self.relay_http.encode("utf-8")[:255]
            out.append(len(ws_b))
            out.extend(ws_b)
            out.append(len(http_b))
            out.extend(http_b)
        return INVITE_PREFIX + b64url_encode(bytes(out))

    @classmethod
    def decode(cls, code: str) -> PairingInvite:
        clean = code.strip()
        if not clean.startswith(INVITE_PREFIX):
            raise ValueError("Invalid pairing code prefix (expected sp2_)")
        try:
            buf = b64url_decode(clean[len(INVITE_PREFIX) :])
            if len(buf) < 47 or buf[0] != 2:
                raise ValueError("Unsupported or truncated pairing code")
            flags = buf[1]
            (expires_at,) = struct.unpack(">I", buf[2:6])
            nonce_hex = buf[6:14].hex()
            owner_hex = buf[14:46].hex()
            pos = 46
            if flags & _FLAG_SAME_HOST:
                host_hex = owner_hex
            else:
                if len(buf) < pos + 32:
                    raise ValueError("Truncated host pubkey")
                host_hex = buf[pos : pos + 32].hex()
                pos += 32
            if len(buf) < pos + 1:
                raise ValueError("Truncated host name")
            name_len = buf[pos]
            pos += 1
            host_name = buf[pos : pos + name_len].decode("utf-8") or "syke-host"
            pos += name_len
            if flags & _FLAG_DEFAULT_RELAY:
                relay_ws = DEFAULT_RELAY_WS
                relay_http = DEFAULT_RELAY_HTTP
            else:
                ws_len = buf[pos]
                pos += 1
                relay_ws = buf[pos : pos + ws_len].decode("utf-8")
                pos += ws_len
                http_len = buf[pos]
                pos += 1
                relay_http = buf[pos : pos + http_len].decode("utf-8")
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(f"Invalid pairing code: {exc}") from exc

        inv = cls(
            owner_pubkey=owner_hex.lower(),
            host_pubkey=host_hex.lower(),
            host_name=host_name,
            relay_ws=relay_ws,
            relay_http=relay_http,
            nonce=nonce_hex.lower(),
            expires_at=int(expires_at),
            allow_coadmin=bool(flags & _FLAG_ALLOW_COADMIN),
        )
        if time.time() > inv.expires_at:
            raise ValueError(
                "Pairing code has expired — run `syke peers pair` again on a co-admin machine."
            )
        return inv


def compute_safety_code(owner_pubkey: str, joiner_pubkey: str, nonce: str) -> str:
    """Return a deterministic 6-digit SAS verification code (e.g. '482-917')."""
    material = f"syke-sas-v1|{owner_pubkey.lower()}|{joiner_pubkey.lower()}|{nonce}".encode()
    digest = hashlib.sha256(material).digest()
    num = int.from_bytes(digest[:4], "big") % 1_000_000
    s = f"{num:06d}"
    return f"{s[:3]}-{s[3:]}"


def create_pairing_invite(
    *,
    home: Path | None = None,
    relay_ws_override: str | None = None,
    ttl_seconds: int = INVITE_TTL_SECONDS,
    allow_coadmin: bool = True,
) -> PairingInvite:
    """Create a short-lived pairing invite. Browser invites MUST pass allow_coadmin=False."""
    state = ensure_owner_host_initialized(home=home)
    cfg = load_network_config(home=home)
    relay_ws = relay_ws_override or (
        cfg.ws_relays[0] if cfg.ws_relays else "wss://relay.mysyke.com"
    )
    this_dev = state["this_device"]
    raw_name = str(this_dev.get("name") or "syke-host").strip() or "syke-host"
    # Keep invite host label compact (<= 20 UTF-8 bytes) so sp2_ codes stay
    # <= 140 chars and QR density stays low even on long UUID/FQDN hostnames.
    compact_name = raw_name.encode("utf-8")[:20].decode("utf-8", errors="ignore").strip()
    if not compact_name:
        compact_name = "syke-host"
    return PairingInvite(
        owner_pubkey=str(state["owner_pubkey"]),
        host_pubkey=str(this_dev["pubkey"]),
        host_name=compact_name,
        relay_ws=relay_ws,
        relay_http=cfg.relay_url,
        nonce=secrets.token_hex(8),
        expires_at=int(time.time()) + ttl_seconds,
        allow_coadmin=bool(allow_coadmin),
    )


def _joiner_eligible_for_coadmin(
    invite: PairingInvite, req: dict[str, Any], joiner_os: str
) -> bool:
    if not invite.allow_coadmin:
        return False
    if not bool(req.get("request_coadmin", False)):
        return False
    os_lc = joiner_os.strip().lower()
    if any(m in os_lc for m in _NON_ADMIN_OS_MARKERS):
        return False
    return True


async def host_wait_and_approve(
    invite: PairingInvite,
    *,
    confirm_callback: Callable[[str, str, str], bool],
    home: Path | None = None,
    poll_interval_s: float = 1.0,
    grant_coadmin: bool | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> dict[str, Any] | None:
    """Host side (`syke peers pair`): wait over relay, verify SAS, issue cert + roster."""
    if cancel_check and cancel_check():
        return None
    owner = load_or_create_owner_identity(home=home)
    dev = load_or_create_device_identity(home=home)
    seen_event_ids: set[str] = set()

    # Connect using owner keys so host can publish kind:30000 allowlist + kind:30078 roster!
    async with RelayClient(owner.keys, [invite.relay_ws]) as rc:
        if cancel_check and cancel_check():
            return None
        notifs = await rc.subscribe_pairing([invite.host_pubkey, invite.owner_pubkey])
        step_timeout = (
            min(poll_interval_s, 0.2) if cancel_check is not None else min(poll_interval_s, 1.5)
        )
        while time.time() < invite.expires_at:
            if cancel_check and cancel_check():
                return None
            evt = await rc.next_event(notifs, timeout_s=step_timeout)
            if cancel_check and cancel_check():
                return None
            if evt is None:
                continue
            eid = evt.id().to_hex()
            if eid in seen_event_ids:
                continue
            seen_event_ids.add(eid)
            if not evt.verify():
                continue
            joiner_pk = evt.author()
            plaintext = None
            for sk in (dev.keys.secret_key(), owner.keys.secret_key()):
                try:
                    plaintext = nip44_decrypt(sk, joiner_pk, evt.content())
                    break
                except Exception:
                    continue
            if not plaintext:
                continue
            try:
                req = json.loads(plaintext)
            except json.JSONDecodeError:
                continue
            if req.get("type") != "pair_request" or req.get("nonce") != invite.nonce:
                continue

            joiner_hex = joiner_pk.to_hex()
            joiner_name = str(req.get("device_name") or "new-device")
            joiner_os = str(req.get("device_os") or "unknown")
            sas = compute_safety_code(invite.owner_pubkey, joiner_hex, invite.nonce)

            if cancel_check and cancel_check():
                return None
            # Run human SAS confirmation off the asyncio loop so the shared Nostr loop
            # (and SykeNetRuntime) stays 100% responsive while awaiting approval.
            approved = await asyncio.to_thread(confirm_callback, joiner_name, joiner_os, sas)
            if cancel_check and cancel_check():
                return None
            if not approved:
                raise PermissionError("Pairing cancelled by user.")

            should_grant_admin = (
                bool(grant_coadmin)
                if grant_coadmin is not None
                else _joiner_eligible_for_coadmin(invite, req, joiner_os)
            )
            # Hard safety boundary: NEVER send owner.nsec to browsers/iPads even if requested
            if any(m in joiner_os.strip().lower() for m in _NON_ADMIN_OS_MARKERS):
                should_grant_admin = False

            cert_json = sign_device_cert(
                owner,
                device_pubkey_hex=joiner_hex,
                device_name=joiner_name,
                device_os=joiner_os,
            )
            state = register_paired_peer(
                peer_pubkey=joiner_hex,
                peer_name=joiner_name,
                peer_os=joiner_os,
                cert_json=cert_json,
                is_admin=should_grant_admin,
                home=home,
            )

            # 1. Update relay allowlist live via owner-signed kind:30000
            allowed = [
                str(state["this_device"]["pubkey"]),
                *active_peer_pubkeys(state),
            ]
            allow_evt = build_allowlist_update_event(owner, allowed)
            await rc.send_event(allow_evt)

            # 2. Publish owner-signed replaceable kind:30078 syke-roster (survives >30d sleeps)
            roster_evt, _roster_body = build_roster_event(owner, state)
            save_devices_state(state, home=home)
            await rc.send_event(roster_evt)
            roster_evt_json = roster_evt.as_json()

            # 3. Reply encrypted over NIP-44 with signed certs, roster, and optional co-admin key
            reply_dict: dict[str, Any] = {
                "type": "pair_approved",
                "nonce": invite.nonce,
                "owner_pubkey": invite.owner_pubkey,
                "host_pubkey": invite.host_pubkey,
                "host_name": invite.host_name,
                "host_cert_json": state["this_device"]["cert_json"],
                "device_cert_json": cert_json,
                "roster_event_json": roster_evt_json,
                "relay_url": invite.relay_http,
                "relay_ws": invite.relay_ws,
                "is_admin": should_grant_admin,
            }
            if should_grant_admin:
                reply_dict["owner_secret_hex"] = owner.keys.secret_key().to_hex()

            reply_body = json.dumps(reply_dict, separators=(",", ":"))
            enc_reply = nip44_encrypt(
                owner.keys.secret_key(), joiner_pk, reply_body, Nip44Version.V2
            )
            reply_evt = (
                EventBuilder(Kind(PAIR_EVENT_KIND), enc_reply)
                .tags([Tag.parse(["p", joiner_hex]), Tag.parse(["d", invite.nonce])])
                .finalize(owner.keys)
            )
            await rc.send_event(reply_evt)

            # 4. Notify existing peers of updated roster + backfill cards (outbox-only drain!)
            backfilled = 0
            try:
                from syke.net.sync import (
                    backfill_cards_to_peers,
                    drain_outbox_only,
                    queue_envelope_to_peers,
                )

                other_peers = [pk for pk in active_peer_pubkeys(state) if pk != joiner_hex]
                if other_peers:
                    queue_envelope_to_peers(
                        msg_type="peer/roster",
                        payload={"roster_event_json": roster_evt_json},
                        target_pubkeys=other_peers,
                        ttl_s=30 * 86400,
                        priority=10,
                        home=home,
                    )
                backfilled = backfill_cards_to_peers(target_pubkeys=[joiner_hex], home=home)
                if backfilled > 0 or other_peers:
                    await drain_outbox_only(
                        home=home,
                        relay_urls_override=[invite.relay_ws],
                    )
            except Exception:
                pass  # Durable in outbox.sqlite; daemon runtime drains automatically.

            return {
                "paired_name": joiner_name,
                "paired_os": joiner_os,
                "paired_pubkey": joiner_hex,
                "safety_code": sas,
                "is_admin": should_grant_admin,
                "backfilled_cards": backfilled,
            }

    raise TimeoutError("Pairing invite timed out waiting for the other machine.")


async def joiner_request_and_finish(
    invite: PairingInvite,
    *,
    confirm_callback: Callable[[str, str], bool],
    home: Path | None = None,
    device_name: str | None = None,
    poll_interval_s: float = 1.0,
    request_coadmin: bool = True,
) -> dict[str, Any]:
    """Joiner side (`syke peers join`): verify SAS, send pair_request, save cert + co-admin key."""
    dev = load_or_create_device_identity(home=home, device_name=device_name)
    sas = compute_safety_code(invite.owner_pubkey, dev.pubkey_hex, invite.nonce)

    if not await asyncio.to_thread(confirm_callback, invite.host_name, sas):
        raise PermissionError("Pairing cancelled by user.")

    want_coadmin = bool(request_coadmin and invite.allow_coadmin)
    owner_pk = PublicKey.parse(invite.owner_pubkey)
    req_body = json.dumps(
        {
            "type": "pair_request",
            "nonce": invite.nonce,
            "device_name": dev.device_name,
            "device_os": dev.os_name,
            "device_pubkey": dev.pubkey_hex,
            "request_coadmin": want_coadmin,
        },
        separators=(",", ":"),
    )
    enc_req = nip44_encrypt(dev.keys.secret_key(), owner_pk, req_body, Nip44Version.V2)
    req_evt = (
        EventBuilder(Kind(PAIR_EVENT_KIND), enc_req)
        .tags([Tag.parse(["p", invite.owner_pubkey]), Tag.parse(["p", invite.host_pubkey])])
        .finalize(dev.keys)
    )

    async with RelayClient(dev.keys, [invite.relay_ws]) as rc:
        notifs = await rc.subscribe_pairing([dev.pubkey_hex])
        delivered = False
        last_send = 0.0

        while time.time() < invite.expires_at:
            now = time.time()
            # Re-broadcast the ephemeral kind:21059 request every 3s until approved so a
            # host that finishes subscribing slightly after the joiner still receives it
            # (host deduplicates by event id).
            resend_interval = 3.0 if delivered else 1.0
            if (now - last_send) >= resend_interval:
                last_send = now
                ok_cnt, failed = await rc.send_event(req_evt)
                if ok_cnt > 0:
                    delivered = True
                elif not delivered and not any("mute:" in msg.lower() for msg in failed.values()):
                    raise RuntimeError(
                        f"Could not deliver pairing request to {invite.relay_ws}: {failed}"
                    )
            evt = await rc.next_event(notifs, timeout_s=min(poll_interval_s, 1.0))
            if evt is None:
                continue
            if not evt.verify() or evt.author().to_hex() != invite.owner_pubkey:
                continue
            try:
                plain = nip44_decrypt(dev.keys.secret_key(), owner_pk, evt.content())
                msg = json.loads(plain)
            except Exception:
                continue
            if msg.get("type") != "pair_approved" or msg.get("nonce") != invite.nonce:
                continue

            cert_json = str(msg["device_cert_json"])
            verify_device_cert(
                cert_json,
                expected_owner_hex=invite.owner_pubkey,
                expected_device_hex=dev.pubkey_hex,
            )
            host_cert = str(msg.get("host_cert_json") or "")
            if host_cert:
                verify_device_cert(
                    host_cert,
                    expected_owner_hex=invite.owner_pubkey,
                    expected_device_hex=invite.host_pubkey,
                )

            # Decision 1A: Install co-admin owner.nsec ONLY if SAS-verified & explicitly granted.
            # Otherwise archive any stale pre-join orphan owner.nsec so it can never break uploads.
            owner_secret_hex = msg.get("owner_secret_hex")
            is_coadmin = False
            if isinstance(owner_secret_hex, str) and owner_secret_hex.strip() and want_coadmin:
                install_coadmin_owner_key(
                    owner_secret_hex,
                    expected_owner_pubkey_hex=invite.owner_pubkey,
                    home=home,
                )
                is_coadmin = True
            else:
                archive_orphan_owner_key(home=home)

            state = load_devices_state(home=home)
            state["owner_pubkey"] = invite.owner_pubkey
            state["is_owner_host"] = is_coadmin
            state["this_device"] = {
                "pubkey": dev.pubkey_hex,
                "name": dev.device_name,
                "os": dev.os_name,
                "role": "own_device",
                "is_admin": is_coadmin,
                "cert_json": cert_json,
                "paired_at": int(time.time()),
            }
            peers = state.setdefault("peers", {})
            peers[invite.host_pubkey] = {
                "pubkey": invite.host_pubkey,
                "name": invite.host_name,
                "os": "host",
                "role": "own_device",
                "is_admin": True,
                "cert_json": host_cert,
                "paired_at": int(time.time()),
            }
            state.setdefault("revoked", {})
            save_devices_state(state, home=home)

            # Persist host relay_url & relay_ws so self-hosted/custom relays survive join.
            approved_relay_url = (
                str(msg.get("relay_url") or invite.relay_http or "").strip().rstrip("/")
            )
            approved_relay_ws = (
                str(msg.get("relay_ws") or invite.relay_ws or "").strip().rstrip("/")
            )
            if not approved_relay_url and approved_relay_ws:
                if approved_relay_ws.startswith("wss://"):
                    approved_relay_url = "https://" + approved_relay_ws[len("wss://") :]
                elif approved_relay_ws.startswith("ws://"):
                    approved_relay_url = "http://" + approved_relay_ws[len("ws://") :]
                else:
                    approved_relay_url = approved_relay_ws
            if approved_relay_url:
                existing_cfg = load_network_config(home=home)
                expected_ws = (
                    "wss://" + approved_relay_url[len("https://") :]
                    if approved_relay_url.startswith("https://")
                    else "ws://" + approved_relay_url[len("http://") :]
                    if approved_relay_url.startswith("http://")
                    else approved_relay_url
                )
                backup_relays = list(existing_cfg.backup_relays)
                if (
                    approved_relay_ws
                    and approved_relay_ws != expected_ws
                    and approved_relay_ws not in backup_relays
                ):
                    backup_relays.insert(0, approved_relay_ws)
                save_network_config(
                    NetworkConfig(
                        relay_url=approved_relay_url,
                        viewer_url=existing_cfg.viewer_url,
                        public_url=existing_cfg.public_url,
                        backup_relays=tuple(backup_relays),
                        lan_peers=existing_cfg.lan_peers,
                    ),
                    home=home,
                )

            # Apply owner-signed roster if provided (multi-machine mesh discovery on join)
            roster_json = msg.get("roster_event_json")
            if isinstance(roster_json, str) and roster_json.strip():
                try:
                    roster_payload = verify_roster_event(
                        roster_json, expected_owner_hex=invite.owner_pubkey
                    )
                    apply_verified_roster(roster_payload, home=home)
                except ValueError:
                    pass

            return {
                "host_name": invite.host_name,
                "host_pubkey": invite.host_pubkey,
                "device_name": dev.device_name,
                "safety_code": sas,
                "is_admin": is_coadmin,
                "relay_url": approved_relay_url,
                "relay_ws": approved_relay_ws,
            }

    raise TimeoutError("Timed out waiting for host approval.")
