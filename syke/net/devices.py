"""Revocable per-device Nostr keys, owner-signed own_device certs, roster, and allowlist updates."""

from __future__ import annotations

import json
import os
import platform
import secrets
import socket
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nostr_sdk import Event, EventBuilder, Keys, Kind, Tag

from syke.net.keys import (
    SykeIdentity,
    load_or_create_owner_identity,
    load_owner_identity_if_present,
)


@dataclass(frozen=True)
class DeviceIdentity:
    device_name: str
    os_name: str
    pubkey_hex: str
    keys: Keys
    key_path: Path


def _net_dir(*, home: Path | None = None) -> Path:
    base = (home or Path.home()).expanduser().resolve()
    d = base / ".syke" / "network"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    if sys.platform != "win32":
        os.chmod(d, 0o700)
    return d


def _keys_dir(*, home: Path | None = None) -> Path:
    d = _net_dir(home=home) / "keys"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    if sys.platform != "win32":
        os.chmod(d, 0o700)
    return d


def _atomic_write_text(path: Path, text: str, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    try:
        tmp.write_text(text, encoding="utf-8")
        if sys.platform != "win32":
            os.chmod(tmp, mode)
        tmp.replace(path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _atomic_json(path: Path, data: dict[str, Any]) -> None:
    _atomic_write_text(path, json.dumps(data, indent=2) + "\n", mode=0o600)


def default_device_name() -> str:
    host = socket.gethostname().split(".")[0].strip()
    return host or "syke-device"


def load_or_create_device_identity(
    *,
    home: Path | None = None,
    device_name: str | None = None,
) -> DeviceIdentity:
    """Load or generate this machine's revocable keypair (~/.syke/network/keys/device.nsec)."""
    kdir = _keys_dir(home=home)
    key_path = kdir / "device.nsec"
    if key_path.is_file():
        keys = Keys.parse(key_path.read_text(encoding="utf-8").strip())
    else:
        keys = Keys.generate()
        _atomic_write_text(key_path, keys.secret_key().to_hex() + "\n", mode=0o600)
    if sys.platform != "win32":
        os.chmod(key_path, 0o600)
    return DeviceIdentity(
        device_name=device_name or default_device_name(),
        os_name=platform.system() or sys.platform,
        pubkey_hex=keys.public_key().to_hex(),
        keys=keys,
        key_path=key_path,
    )


def sign_device_cert(
    owner: SykeIdentity,
    *,
    device_pubkey_hex: str,
    device_name: str,
    device_os: str = "unknown",
    role: str = "own_device",
) -> str:
    """Create an offline-verifiable Nostr event delegating ``role`` to ``device_pubkey_hex``."""
    body = json.dumps(
        {
            "v": 1,
            "role": role,
            "owner_pubkey": owner.pubkey_hex,
            "device_pubkey": device_pubkey_hex.lower(),
            "device_name": device_name,
            "device_os": device_os,
            "issued_at": int(time.time()),
        },
        separators=(",", ":"),
    )
    tags = [
        Tag.parse(["d", f"syke-device-cert:{device_pubkey_hex.lower()}"]),
        Tag.parse(["p", device_pubkey_hex.lower()]),
        Tag.parse(["role", role]),
        Tag.parse(["name", device_name]),
    ]
    evt = EventBuilder(Kind(30078), body).tags(tags).finalize(owner.keys)
    return evt.as_json()


def verify_device_cert(
    cert_json: str,
    *,
    expected_owner_hex: str,
    expected_device_hex: str,
    revoked_pubkeys: set[str] | None = None,
) -> dict[str, Any]:
    """Verify Schnorr signature, owner chain, device binding, and revocation status."""
    if not cert_json or not isinstance(cert_json, str):
        raise ValueError("Missing own_device delegation cert")
    evt = Event.from_json(cert_json)
    if not evt.verify():
        raise ValueError("Invalid Schnorr signature on device cert")
    if evt.kind().as_u16() != 30078:
        raise ValueError(f"Unexpected cert event kind: {evt.kind().as_u16()}")
    if evt.author().to_hex() != expected_owner_hex.lower():
        raise ValueError("Device cert is not signed by trusted owner_pubkey")

    claims = json.loads(evt.content())
    if not isinstance(claims, dict) or claims.get("v") != 1:
        raise ValueError("Malformed device cert payload")
    if claims.get("role") != "own_device":
        raise ValueError(f"Unsupported device cert role: {claims.get('role')!r}")
    cert_dev = str(claims.get("device_pubkey", "")).lower()
    if cert_dev != expected_device_hex.lower():
        raise ValueError("Device cert pubkey does not match sender")
    if revoked_pubkeys and cert_dev in {p.lower() for p in revoked_pubkeys}:
        raise ValueError(f"Device {cert_dev[:12]} has been revoked")
    return claims


def sign_revocation_cert(
    owner: SykeIdentity,
    *,
    revoked_pubkey_hex: str,
    revoked_at: int | None = None,
) -> str:
    """Create an owner-signed revocation cert (kind:30078) verifiable offline by all peers."""
    target = revoked_pubkey_hex.lower().strip()
    ts = int(revoked_at if revoked_at is not None else time.time())
    body = json.dumps(
        {
            "v": 1,
            "role": "revocation",
            "owner_pubkey": owner.pubkey_hex,
            "revoked_pubkey": target,
            "revoked_at": ts,
        },
        separators=(",", ":"),
    )
    tags = [
        Tag.parse(["d", f"syke-revocation:{target}"]),
        Tag.parse(["p", target]),
        Tag.parse(["role", "revocation"]),
    ]
    evt = EventBuilder(Kind(30078), body).tags(tags).finalize(owner.keys)
    return evt.as_json()


def verify_revocation_cert(
    cert_json: str,
    *,
    expected_owner_hex: str,
) -> dict[str, Any]:
    """Verify an owner-signed device revocation certificate."""
    if not cert_json or not isinstance(cert_json, str):
        raise ValueError("Missing owner-signed revocation cert")
    evt = Event.from_json(cert_json)
    if not evt.verify():
        raise ValueError("Invalid Schnorr signature on revocation cert")
    if evt.kind().as_u16() != 30078:
        raise ValueError(f"Unexpected revocation event kind: {evt.kind().as_u16()}")
    if evt.author().to_hex() != expected_owner_hex.lower():
        raise ValueError("Revocation cert is not signed by trusted owner_pubkey")
    claims = json.loads(evt.content())
    if not isinstance(claims, dict) or claims.get("role") != "revocation":
        raise ValueError("Malformed revocation cert payload")
    revoked_pk = str(claims.get("revoked_pubkey") or "").lower().strip()
    if len(revoked_pk) != 64:
        raise ValueError("Revocation cert missing valid revoked_pubkey")
    return claims


def build_allowlist_update_event(owner: SykeIdentity, allowed_pubkeys: list[str]) -> Event:
    """Build owner-signed kind:30000 allowlist event recognized by syke-relay for live updates."""
    unique = list(dict.fromkeys([owner.pubkey_hex, *(p.lower() for p in allowed_pubkeys if p)]))
    tags = [Tag.parse(["d", "syke-allowlist"])] + [Tag.parse(["p", pk]) for pk in unique]
    return EventBuilder(Kind(30000), "Syke allowlist").tags(tags).finalize(owner.keys)


def build_roster_event(owner: SykeIdentity, state: dict[str, Any]) -> tuple[Event, dict[str, Any]]:
    """Build owner-signed replaceable kind:30078 (`d=syke-roster`) of active/revoked peers.

    Increments monotonic ``roster_seq`` inside ``state`` so any waking machine catches up
    cleanly even after both machines were shut down for weeks.
    """
    next_seq = int(state.get("roster_seq") or 0) + 1
    now = int(time.time())
    state["roster_seq"] = next_seq

    devices_map: dict[str, dict[str, Any]] = {}
    this_dev = state.get("this_device")
    if isinstance(this_dev, dict) and this_dev.get("pubkey"):
        pk = str(this_dev["pubkey"]).lower()
        devices_map[pk] = {
            "pubkey": pk,
            "name": str(this_dev.get("name") or pk[:12]),
            "os": str(this_dev.get("os") or "unknown"),
            "role": str(this_dev.get("role") or "own_device"),
            "cert_json": str(this_dev.get("cert_json") or ""),
            "is_admin": bool(state.get("is_owner_host")),
            "paired_at": int(this_dev.get("paired_at") or now),
        }

    revoked_clean: dict[str, int] = {
        str(k).lower(): int(v) for k, v in (state.get("revoked") or {}).items()
    }
    for pk, info in (state.get("peers") or {}).items():
        pk_lc = str(pk).lower()
        if pk_lc in revoked_clean or not isinstance(info, dict):
            continue
        devices_map[pk_lc] = {
            "pubkey": pk_lc,
            "name": str(info.get("name") or pk_lc[:12]),
            "os": str(info.get("os") or "unknown"),
            "role": str(info.get("role") or "own_device"),
            "cert_json": str(info.get("cert_json") or ""),
            "is_admin": bool(info.get("is_admin", False)),
            "paired_at": int(info.get("paired_at") or now),
        }

    body_dict = {
        "v": 2,
        "owner_pubkey": owner.pubkey_hex,
        "roster_seq": next_seq,
        "updated_at": now,
        "devices": devices_map,
        "revoked": revoked_clean,
    }
    tags = [
        Tag.parse(["d", "syke-roster"]),
        Tag.parse(["seq", str(next_seq)]),
    ]
    evt = (
        EventBuilder(Kind(30078), json.dumps(body_dict, separators=(",", ":")))
        .tags(tags)
        .finalize(owner.keys)
    )
    return evt, body_dict


def verify_roster_event(
    event_or_json: Event | str,
    *,
    expected_owner_hex: str,
) -> dict[str, Any]:
    """Verify Schnorr signature and owner binding on a replaceable kind:30078 syke-roster event."""
    evt = Event.from_json(event_or_json) if isinstance(event_or_json, str) else event_or_json
    if not evt.verify():
        raise ValueError("Invalid Schnorr signature on syke-roster event")
    if evt.kind().as_u16() != 30078:
        raise ValueError(f"Unexpected roster event kind: {evt.kind().as_u16()}")
    if evt.author().to_hex() != expected_owner_hex.lower():
        raise ValueError("syke-roster event is not signed by trusted owner_pubkey")
    payload = json.loads(evt.content())
    if not isinstance(payload, dict) or payload.get("v") != 2:
        raise ValueError("Malformed syke-roster payload")
    if str(payload.get("owner_pubkey") or "").lower() != expected_owner_hex.lower():
        raise ValueError("syke-roster owner_pubkey mismatch")
    if not isinstance(payload.get("roster_seq"), int) or payload["roster_seq"] < 1:
        raise ValueError("syke-roster missing valid monotonic roster_seq")
    return payload


def apply_verified_roster(
    roster: dict[str, Any],
    *,
    home: Path | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Apply an owner-verified roster snapshot monotonically. Returns (applied, state)."""
    state = load_devices_state(home=home)
    expected_owner = str(state.get("owner_pubkey") or "").lower()
    if expected_owner and str(roster.get("owner_pubkey") or "").lower() != expected_owner:
        return False, state

    incoming_seq = int(roster.get("roster_seq") or 0)
    current_seq = int(state.get("roster_seq") or 0)
    if incoming_seq < current_seq:
        return False, state

    this_pk = str((state.get("this_device") or {}).get("pubkey") or "").lower()
    revoked: dict[str, int] = {
        str(k).lower(): int(v) for k, v in (state.get("revoked") or {}).items()
    }
    for pk, ts in (roster.get("revoked") or {}).items():
        pk_lc = str(pk).lower()
        revoked[pk_lc] = max(revoked.get(pk_lc, 0), int(ts or time.time()))

    peers = dict(state.get("peers") or {})
    # Remove any newly revoked keys from peers
    for rpk in list(revoked):
        peers.pop(rpk, None)

    # Merge active devices from owner roster (verifying individual device certs if present)
    owner_hex = str(roster.get("owner_pubkey") or expected_owner).lower()
    for pk, info in (roster.get("devices") or {}).items():
        pk_lc = str(pk).lower()
        if pk_lc == this_pk or pk_lc in revoked or not isinstance(info, dict):
            continue
        cert_json = str(info.get("cert_json") or "")
        if cert_json:
            try:
                verify_device_cert(
                    cert_json,
                    expected_owner_hex=owner_hex,
                    expected_device_hex=pk_lc,
                    revoked_pubkeys=set(revoked.keys()),
                )
            except ValueError:
                continue
        peers[pk_lc] = {
            "pubkey": pk_lc,
            "name": str(info.get("name") or pk_lc[:12]),
            "os": str(info.get("os") or "unknown"),
            "role": str(info.get("role") or "own_device"),
            "cert_json": cert_json,
            "is_admin": bool(info.get("is_admin", False)),
            "paired_at": int(info.get("paired_at") or time.time()),
        }

    state["roster_seq"] = incoming_seq
    state["peers"] = peers
    state["revoked"] = revoked
    save_devices_state(state, home=home)
    return True, state


def load_devices_state(*, home: Path | None = None) -> dict[str, Any]:
    path = _net_dir(home=home) / "devices.json"
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return {
        "owner_pubkey": "",
        "is_owner_host": False,
        "roster_seq": 0,
        "this_device": {},
        "peers": {},
        "revoked": {},
    }


def save_devices_state(state: dict[str, Any], *, home: Path | None = None) -> Path:
    path = _net_dir(home=home) / "devices.json"
    _atomic_json(path, state)
    return path


def has_coadmin_authority(state: dict[str, Any], *, home: Path | None = None) -> bool:
    """Return True if this machine holds the matching owner.nsec for the active mesh."""
    if not state.get("is_owner_host"):
        return False
    expected = str(state.get("owner_pubkey") or "").lower()
    owner = load_owner_identity_if_present(home=home)
    if owner is None:
        return False
    return not expected or owner.pubkey_hex.lower() == expected


def ensure_owner_host_initialized(*, home: Path | None = None) -> dict[str, Any]:
    """Ensure this machine has owner + device keys and a self-signed own_device cert.

    Refuses to overwrite an already-paired non-admin device's ``devices.json`` so an
    orphan ``owner.nsec`` or accidental bare ``syke peers pair`` can never wipe pairing state.
    """
    state = load_devices_state(home=home)
    existing_owner = str(state.get("owner_pubkey") or "").strip()
    existing_dev = state.get("this_device") or {}
    if existing_owner and state.get("is_owner_host") is False and existing_dev.get("pubkey"):
        raise PermissionError(
            "This machine is paired as a non-admin device "
            f"(owner {existing_owner[:12]}…). Run `syke peers pair` from a co-admin machine, "
            "or re-pair this machine with co-admin authority."
        )

    owner = load_or_create_owner_identity(home=home)
    dev = load_or_create_device_identity(home=home)

    has_cert = bool(existing_dev.get("cert_json"))
    if state.get("owner_pubkey") != owner.pubkey_hex or not has_cert:
        cert = sign_device_cert(
            owner,
            device_pubkey_hex=dev.pubkey_hex,
            device_name=dev.device_name,
            device_os=dev.os_name,
        )
        state["owner_pubkey"] = owner.pubkey_hex
        state["is_owner_host"] = True
        state.setdefault("roster_seq", 0)
        state["this_device"] = {
            "pubkey": dev.pubkey_hex,
            "name": dev.device_name,
            "os": dev.os_name,
            "role": "own_device",
            "is_admin": True,
            "cert_json": cert,
            "paired_at": int(time.time()),
        }
        state.setdefault("peers", {})
        state.setdefault("revoked", {})
        save_devices_state(state, home=home)
    return state


def _deduplicate_peer_name(
    peer_name: str,
    *,
    peer_pubkey: str,
    peers: dict[str, Any],
    revoked: dict[str, Any],
) -> str:
    """Return a unique display name among active peers (re-pairing same pubkey keeps its name)."""
    pk_lc = peer_pubkey.lower()
    base = str(peer_name or "").strip() or pk_lc[:12]
    revoked_lc = {str(k).lower() for k in revoked}
    used_lc = {
        str(info.get("name") or "").strip().lower()
        for other_pk, info in peers.items()
        if str(other_pk).lower() != pk_lc
        and str(other_pk).lower() not in revoked_lc
        and isinstance(info, dict)
        and str(info.get("name") or "").strip()
    }
    if base.lower() not in used_lc:
        return base
    suffix = 2
    while f"{base} {suffix}".lower() in used_lc:
        suffix += 1
    return f"{base} {suffix}"


def register_paired_peer(
    *,
    peer_pubkey: str,
    peer_name: str,
    peer_os: str,
    cert_json: str,
    is_admin: bool = False,
    home: Path | None = None,
) -> dict[str, Any]:
    state = load_devices_state(home=home)
    peers = state.setdefault("peers", {})
    revoked = state.setdefault("revoked", {})
    pk = peer_pubkey.lower()
    final_name = _deduplicate_peer_name(
        peer_name,
        peer_pubkey=pk,
        peers=peers,
        revoked=revoked,
    )
    peers[pk] = {
        "pubkey": pk,
        "name": final_name,
        "os": peer_os,
        "role": "own_device",
        "is_admin": bool(is_admin),
        "cert_json": cert_json,
        "paired_at": int(time.time()),
    }
    revoked.pop(pk, None)
    save_devices_state(state, home=home)
    return state


def revoke_device(name_or_pubkey: str, *, home: Path | None = None) -> tuple[str, dict[str, Any]]:
    """Revoke a paired device by name or pubkey prefix; returns (revoked_pubkey, updated_state)."""
    state = load_devices_state(home=home)
    peers = state.setdefault("peers", {})
    revoked = state.setdefault("revoked", {})
    revoked_lc = {str(k).lower() for k in revoked}
    needle = name_or_pubkey.strip().lower()
    if not needle:
        raise ValueError(f"No paired device matching {name_or_pubkey!r}")

    matches: list[tuple[str, dict[str, Any]]] = []
    for pk, info in peers.items():
        pk_lc = str(pk).lower()
        if pk_lc in revoked_lc or not isinstance(info, dict):
            continue
        if (
            pk_lc == needle
            or pk_lc.startswith(needle)
            or str(info.get("name", "")).strip().lower() == needle
        ):
            matches.append((pk, info))

    if not matches:
        raise ValueError(f"No paired device matching {name_or_pubkey!r}")
    if len(matches) > 1:
        exact_pk = [(pk, info) for pk, info in matches if str(pk).lower() == needle]
        if len(exact_pk) == 1:
            matches = exact_pk
        else:
            candidates = ", ".join(
                f"{str(info.get('name') or str(pk)[:12])} ({str(pk)[:12]})" for pk, info in matches
            )
            raise ValueError(
                f"Ambiguous device {name_or_pubkey!r} matches {len(matches)} paired devices: "
                f"{candidates}. Specify an unambiguous pubkey prefix."
            )

    target_pk = matches[0][0]
    peers.pop(target_pk, None)
    revoked[str(target_pk).lower()] = int(time.time())
    save_devices_state(state, home=home)
    return target_pk, state


def active_peer_pubkeys(state: dict[str, Any]) -> list[str]:
    revoked = {
        str(k).strip().lower()
        for k in (state.get("revoked") if isinstance(state.get("revoked"), dict) else {})
    }
    peers = state.get("peers") if isinstance(state.get("peers"), dict) else {}
    return [pk for pk in peers if str(pk).strip().lower() not in revoked]


def peer_info_map(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Merge lowercased pubkey -> peer info from canonical ``peers`` and legacy ``devices``."""
    merged: dict[str, dict[str, Any]] = {}
    for key in ("devices", "peers"):
        raw = state.get(key)
        if not isinstance(raw, dict):
            continue
        for pk, info in raw.items():
            pk_lc = str(pk).strip().lower()
            if pk_lc and isinstance(info, dict):
                merged[pk_lc] = info
    return merged


def is_own_device_entry(info: dict[str, Any] | None) -> bool:
    """Return True iff a paired-device entry is an own_device (fail-closed on non-own kinds)."""
    if not isinstance(info, dict):
        return False
    peer_kind = str(info.get("peer_kind") or "").strip().lower()
    role = str(info.get("role") or "").strip().lower()
    if peer_kind and peer_kind != "own_device":
        return False
    if role and role != "own_device":
        return False
    return True


def is_own_device_peer(state: dict[str, Any], pubkey: str) -> bool:
    """Return True iff ``pubkey`` is a non-revoked owner or paired ``own_device`` peer."""
    pk_lc = str(pubkey or "").strip().lower()
    if not pk_lc:
        return False
    revoked = {
        str(k).strip().lower()
        for k in (state.get("revoked") if isinstance(state.get("revoked"), dict) else {})
    }
    if pk_lc in revoked:
        return False
    owner_pk = str(state.get("owner_pubkey") or "").strip().lower()
    if owner_pk and pk_lc == owner_pk:
        return True
    return is_own_device_entry(peer_info_map(state).get(pk_lc))


def own_device_peer_pubkeys(state: dict[str, Any]) -> list[str]:
    """Return active, non-revoked, non-self ``own_device`` peer pubkeys."""
    this_pk = str((state.get("this_device") or {}).get("pubkey") or "").strip().lower()
    revoked = {
        str(k).strip().lower()
        for k in (state.get("revoked") if isinstance(state.get("revoked"), dict) else {})
    }
    peers = peer_info_map(state)
    out: list[str] = []
    seen: set[str] = set()
    for pk in list(active_peer_pubkeys(state)) + list(peers.keys()):
        pk_lc = str(pk).strip().lower()
        if not pk_lc or pk_lc in seen or pk_lc == this_pk or pk_lc in revoked:
            continue
        seen.add(pk_lc)
        if is_own_device_entry(peers.get(pk_lc)):
            out.append(pk_lc)
    return out
