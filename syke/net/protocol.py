"""syke.protocol.v2 (A2A v1.0 over NIP-59 E2EE) + v1 shim and validate-on-dequeue gate."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from nostr_sdk import (
    Event,
    EventBuilder,
    Keys,
    Kind,
    PublicKey,
    Tag,
    UnwrappedGift,
    nip59_make_gift_wrap,
)
from uuid_extensions import uuid7

from syke.net.devices import (
    verify_device_cert,
    verify_revocation_cert,
    verify_roster_event,
)

PROTOCOL_VERSION = "syke.protocol.v2"
LEGACY_PROTOCOL_VERSION = "syke.protocol.v1"
MAX_ASK_HOPS = 2
MAX_FUTURE_SKEW_S = 300
INLINE_ENVELOPE_SPILL_BYTES = 24 * 1024  # Spill >24 KiB payloads to encrypted Blossom blobs

VALID_V2_TYPES = frozenset(
    {
        "peer/card",
        "peer/note",
        "peer/ping",
        "peer/pong",
        "page/card",
        "page/delete",
        "peer/roster",
        "device/revoke",
        "task/request",
        "task/update",
        "task/result",
        "task/cancel",
        "task/steer",
        "thread/sync_req",
        "thread/sync_res",
        "control/action",
        "control/result",
    }
)

LEGACY_V1_TO_V2: dict[str, str] = {
    "page_card": "page/card",
    "memex_delta": "peer/note",
    "remote_ask": "task/request",
    "remote_ask_chunk": "task/update",
    "remote_ask_result": "task/result",
    "device_revoke": "device/revoke",
}

V2_TO_LEGACY_V1: dict[str, str] = {v: k for k, v in LEGACY_V1_TO_V2.items()}

VALID_TYPES = VALID_V2_TYPES | frozenset(LEGACY_V1_TO_V2.keys())


def canonical_msg_type(raw_type: str) -> str:
    """Normalize v1 or v2 wire type to its canonical syke.protocol.v2 message type."""
    if raw_type in VALID_V2_TYPES:
        return raw_type
    if raw_type in LEGACY_V1_TO_V2:
        return LEGACY_V1_TO_V2[raw_type]
    raise ValueError(f"Unknown protocol message type: {raw_type!r}")


class EnvelopeValidationError(ValueError):
    """Raised when a dequeued envelope fails signature, revocation, TTL, replay, or hop gates."""


@dataclass(frozen=True)
class ValidatedEnvelope:
    sender_pubkey: str
    sender_name: str
    envelope_id: str
    msg_type: str
    wire_type: str
    proto: str
    sent_at: int
    ttl_s: int
    hop_count: int
    visited_pubkeys: tuple[str, ...]
    payload: dict[str, Any]


# --- A2A v1.0 JSON Payload Builders ---


def build_a2a_task_request(
    *,
    task_id: str,
    question: str,
    sender_name: str = "",
    context_id: str | None = None,
    page_context: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Wrap a peer question in an A2A v1.0 JSON-RPC message/send payload."""
    body: dict[str, Any] = {
        "jsonrpc": "2.0",
        "method": "message/send",
        "id": task_id,
        "params": {
            "message": {
                "role": "user",
                "messageId": task_id,
                "contextId": context_id or task_id,
                "parts": [{"kind": "text", "text": question}],
            }
        },
        # Flat convenience mirrors for simple clients/browser viewer
        "request_id": task_id,
        "question": question,
        "sender_name": sender_name,
    }
    if page_context:
        body["page_context"] = {
            k: str(v)[:160]
            for k, v in page_context.items()
            if k in {"page_id", "title", "source_machine", "source_ref"} and v
        }
    return body


def extract_task_context(payload: dict[str, Any]) -> dict[str, str]:
    """Extract sanitized optional page_context metadata from a task/request payload."""
    raw = payload.get("page_context")
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for key in ("page_id", "title", "source_machine", "source_ref"):
        val = raw.get(key)
        if isinstance(val, str):
            clean = " ".join(val.split()).strip()[:160]
            if clean:
                out[key] = clean
    return out


def extract_task_conversation(
    payload: dict[str, Any],
    *,
    max_turns: int = 10,
    max_turn_chars: int = 1000,
    max_total_chars: int = 6000,
) -> list[dict[str, str]]:
    """Extract bounded, sanitized prior chat turns from a task/request payload."""
    raw = payload.get("conversation")
    if not isinstance(raw, list):
        return []
    turns: list[dict[str, str]] = []
    total = 0
    for item in raw[-max_turns:]:
        if not isinstance(item, dict):
            continue
        role_raw = str(item.get("role") or "").strip().lower()
        role = (
            "user" if role_raw == "user" else ("syke" if role_raw in {"syke", "assistant"} else "")
        )
        if not role:
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        if len(text) > max_turn_chars:
            text = text[:max_turn_chars].rstrip() + "…"
        if total + len(text) > max_total_chars:
            remaining = max_total_chars - total
            if remaining < 80:
                break
            text = text[:remaining].rstrip() + "…"
        machine = " ".join(str(item.get("machine") or "").split()).strip()[:64]
        entry = {"role": role, "text": text}
        if machine:
            entry["machine"] = machine
        turns.append(entry)
        total += len(text)
    return turns


def extract_task_question(payload: dict[str, Any]) -> tuple[str, str]:
    """Extract (task_id, question) from either A2A v1.0 task/request or legacy v1 remote_ask."""
    task_id = str(payload.get("request_id") or payload.get("id") or "")
    question = str(payload.get("question") or "").strip()
    if not question:
        params = payload.get("params")
        if isinstance(params, dict):
            msg = params.get("message")
            if isinstance(msg, dict):
                parts = msg.get("parts")
                if isinstance(parts, list):
                    texts = [
                        str(p.get("text") or "")
                        for p in parts
                        if isinstance(p, dict) and p.get("kind") == "text"
                    ]
                    question = "\n".join(t for t in texts if t).strip()
    return task_id, question


def build_a2a_task_update(
    *,
    task_id: str,
    state: str = "working",
    status_text: str = "",
    machine: str = "",
    partial_text: str | None = None,
    seq: int | None = None,
    offset: int | None = None,
    delta: str | None = None,
    context_id: str | None = None,
) -> dict[str, Any]:
    """Build an A2A v1.0 TaskStatusUpdateEvent (submitted|working|completed|failed|canceled)."""
    body: dict[str, Any] = {
        "jsonrpc": "2.0",
        "id": task_id,
        "request_id": task_id,
        "machine": machine,
        "status": {
            "state": state,
            "message": status_text,
            "timestamp": int(time.time()),
        },
    }
    if partial_text is not None:
        body["partial_text"] = partial_text
    if seq is not None:
        body["seq"] = int(seq)
    if offset is not None:
        body["offset"] = int(offset)
    if delta is not None:
        body["delta"] = delta
    if context_id:
        body["context_id"] = context_id
    return body


def build_a2a_task_steer(
    *,
    context_id: str,
    message: str,
    task_id: str = "",
    mode: str = "steer",
) -> dict[str, Any]:
    """Build an E2EE `task/steer` payload to steer or queue a follow-up on an active turn."""
    clean_mode = "follow_up" if str(mode or "").strip().lower() == "follow_up" else "steer"
    clean_id = task_id.strip() or context_id.strip()
    return {
        "jsonrpc": "2.0",
        "method": "tasks/steer",
        "id": clean_id,
        "request_id": task_id.strip(),
        "context_id": context_id.strip(),
        "thread_id": context_id.strip(),
        "message": message,
        "mode": clean_mode,
        "params": {
            "id": clean_id,
            "contextId": context_id.strip(),
            "message": message,
            "mode": clean_mode,
        },
    }


def build_thread_sync_req(
    *,
    thread_id: str = "",
    after_seq: int = 0,
    limit: int = 40,
    include_latest: bool = False,
    sync_id: str | None = None,
) -> dict[str, Any]:
    """Build an E2EE `thread/sync_req` payload to list or catch up non-local-only threads."""
    return {
        "sync_id": (sync_id or f"sync-{str(uuid7())[:12]}").strip(),
        "thread_id": thread_id.strip(),
        "after_seq": max(0, int(after_seq)),
        "limit": max(1, min(int(limit), 100)),
        "include_latest": bool(include_latest),
    }


def build_a2a_task_result(
    *,
    task_id: str,
    ok: bool,
    answer: str = "",
    error: str | None = None,
    metadata: dict[str, Any] | None = None,
    machine: str = "",
) -> dict[str, Any]:
    """Build an A2A v1.0 Task result payload with flat v1 mirrors for compatibility."""
    state = "completed" if ok else "failed"
    return {
        "jsonrpc": "2.0",
        "id": task_id,
        "request_id": task_id,
        "ok": ok,
        "machine": machine,
        "answer": answer,
        "error": error,
        "metadata": metadata or {},
        "task": {
            "id": task_id,
            "status": {
                "state": state,
                "timestamp": int(time.time()),
            },
            "artifacts": (
                [{"name": "answer", "parts": [{"kind": "text", "text": answer}]}] if ok else []
            ),
        },
    }


# --- Envelope Builders & Validators ---


def build_envelope(
    *,
    msg_type: str,
    payload: dict[str, Any],
    device_cert: str,
    ttl_s: int = 86400,
    hop_count: int = 1,
    visited_pubkeys: list[str] | None = None,
    envelope_id: str | None = None,
    sent_at: int | None = None,
    proto: str = PROTOCOL_VERSION,
) -> dict[str, Any]:
    canon = canonical_msg_type(msg_type)
    wire_type = canon
    if proto == LEGACY_PROTOCOL_VERSION:
        wire_type = V2_TO_LEGACY_V1.get(canon, canon)
    env: dict[str, Any] = {
        "proto": proto,
        "type": wire_type,
        "id": envelope_id or str(uuid7()),
        "sent_at": int(sent_at if sent_at is not None else time.time()),
        "ttl_s": int(ttl_s),
        "hop_count": int(hop_count),
        "device_cert": device_cert,
        "payload": payload,
    }
    if visited_pubkeys:
        env["visited_pubkeys"] = [str(p).lower() for p in visited_pubkeys]
    return env


def wrap_envelope(
    sender_keys: Keys,
    receiver_pubkey_hex: str,
    envelope: dict[str, Any],
    *,
    expiration_s: int | None = None,
    notify: bool = False,
) -> Event:
    """Encrypt ``envelope`` inside a NIP-59 gift wrap (kind:1059) addressed to receiver.

    NIP-59 fuzzes outer created_at up to -48h, so we only pass a NIP-40 expiration
    when it comfortably exceeds 48h; exact envelope freshness is enforced inside
    validate_envelope_on_dequeue() via sent_at + ttl_s.

    Pass ``notify=True`` ONLY for explicit user-attention events (finished chat reply,
    completed background worker, pending approval card, or proactive alert) so the
    blind relay adds a zero-plaintext ``["push", "1"]`` wake-up hint instead of
    buzzing the user's phone on routine background sync.
    """
    rumor = EventBuilder(
        Kind(14),
        json.dumps(envelope, separators=(",", ":"), ensure_ascii=False),
    ).finalize_unsigned(sender_keys.public_key())
    exp = timedelta(seconds=expiration_s) if expiration_s and expiration_s >= 7 * 86400 else None
    receiver = PublicKey.parse(receiver_pubkey_hex)
    if notify:
        return nip59_make_gift_wrap(
            sender_keys,
            receiver,
            rumor,
            exp,
            [Tag.parse(["push", "1"])],
        )
    return nip59_make_gift_wrap(sender_keys, receiver, rumor, exp)


def unwrap_gift_wrap(receiver_keys: Keys, event: Event) -> tuple[str, dict[str, Any]]:
    """Decrypt a NIP-59 gift wrap and return (sender_pubkey_hex, raw_envelope_dict)."""
    unwrapped = UnwrappedGift.from_gift_wrap(receiver_keys, event)
    sender_hex = unwrapped.sender().to_hex()
    data = json.loads(unwrapped.rumor().content())
    if not isinstance(data, dict):
        raise EnvelopeValidationError("Decrypted rumor content is not a JSON object")
    return sender_hex, data


def validate_envelope_on_dequeue(
    *,
    sender_pubkey_hex: str,
    raw_envelope: dict[str, Any],
    expected_owner_hex: str,
    revoked_pubkeys: set[str],
    seen_ids: set[str],
    self_pubkey_hex: str | None = None,
    now: int | None = None,
) -> ValidatedEnvelope:
    """Enforce mandatory security & anti-echo gates on wake/dequeue before acting on peer msgs.

    Checks:
      1. Protocol version (`syke.protocol.v2` or `syke.protocol.v1` shim) & allowed message type.
      2. Cryptographic own_device delegation cert signed by owner_pubkey (and NOT revoked).
      3. Owner-signed proof on `device/revoke` and `peer/roster` (blocks forged revokes).
      4. Replay protection (envelope id not already processed).
      5. Wall-clock TTL freshness (blocks stale sleep replays).
      6. Strict hop_count + visited_pubkeys cycle guard on `task/request`, and strict hop_count == 1
         + origin_device == sender_pubkey anti-echo invariant on `peer/note`.
    """
    proto = raw_envelope.get("proto")
    if proto not in {PROTOCOL_VERSION, LEGACY_PROTOCOL_VERSION}:
        raise EnvelopeValidationError(f"Unsupported protocol: {proto!r}")

    wire_type = raw_envelope.get("type")
    if not isinstance(wire_type, str) or wire_type not in VALID_TYPES:
        raise EnvelopeValidationError(f"Unsupported envelope type: {wire_type!r}")
    msg_type = canonical_msg_type(wire_type)

    env_id = raw_envelope.get("id")
    if not isinstance(env_id, str) or not env_id.strip():
        raise EnvelopeValidationError("Missing envelope id")
    if env_id in seen_ids:
        raise EnvelopeValidationError(f"Replay detected for envelope id {env_id}")

    sent_at = raw_envelope.get("sent_at")
    ttl_s = raw_envelope.get("ttl_s")
    if not isinstance(sent_at, int) or not isinstance(ttl_s, int) or ttl_s <= 0:
        raise EnvelopeValidationError("Invalid sent_at or ttl_s")

    current_ts = int(now if now is not None else time.time())
    if sent_at > current_ts + MAX_FUTURE_SKEW_S:
        raise EnvelopeValidationError("Envelope sent_at is too far in the future")
    if current_ts > sent_at + ttl_s:
        raise EnvelopeValidationError(
            f"Envelope expired (age={current_ts - sent_at}s > ttl={ttl_s}s)"
        )

    hop_count = raw_envelope.get("hop_count", 1)
    if not isinstance(hop_count, int) or isinstance(hop_count, bool) or hop_count < 1:
        raise EnvelopeValidationError("Invalid hop_count")

    visited_raw = raw_envelope.get("visited_pubkeys")
    visited: tuple[str, ...] = ()
    if isinstance(visited_raw, list):
        visited = tuple(str(p).lower() for p in visited_raw if isinstance(p, str))

    if msg_type == "task/request":
        if hop_count > MAX_ASK_HOPS:
            raise EnvelopeValidationError(
                f"Refused task/request exceeding hop_count limit ({hop_count} > {MAX_ASK_HOPS})"
            )
        if self_pubkey_hex and self_pubkey_hex.lower() in visited:
            raise EnvelopeValidationError(
                "Refused task/request cycle (self already in visited_pubkeys)"
            )

    # Verify sender's delegation cert (or allow root owner key directly)
    sender_lc = sender_pubkey_hex.lower()
    expected_owner_lc = expected_owner_hex.lower()
    revoked_lc = {p.lower() for p in revoked_pubkeys}
    if sender_lc in revoked_lc:
        raise EnvelopeValidationError(f"Sender {sender_lc[:12]} is revoked")

    cert_json = raw_envelope.get("device_cert")
    if sender_lc == expected_owner_lc and not cert_json:
        sender_name = "owner"
    else:
        try:
            claims = verify_device_cert(
                str(cert_json or ""),
                expected_owner_hex=expected_owner_lc,
                expected_device_hex=sender_lc,
                revoked_pubkeys=revoked_lc,
            )
        except ValueError as exc:
            raise EnvelopeValidationError(f"Device cert rejected: {exc}") from exc
        sender_name = str(claims.get("device_name") or sender_lc[:12])

    payload = raw_envelope.get("payload")
    if not isinstance(payload, dict):
        raise EnvelopeValidationError("Envelope payload must be a JSON object")

    # Security Gate: device/revoke MUST be cryptographically signed by owner_pubkey
    if msg_type == "device/revoke":
        if sender_lc != expected_owner_lc:
            rev_cert = payload.get("revocation_cert_json")
            try:
                rev_claims = verify_revocation_cert(
                    str(rev_cert or ""), expected_owner_hex=expected_owner_lc
                )
            except ValueError as exc:
                raise EnvelopeValidationError(
                    f"Forged or unsigned device/revoke rejected: {exc}"
                ) from exc
            claimed_pk = str(payload.get("revoked_pubkey") or "").lower()
            if claimed_pk and claimed_pk != str(rev_claims["revoked_pubkey"]).lower():
                raise EnvelopeValidationError("device/revoke payload does not match signed cert")

    # Security Gate: peer/roster MUST carry an owner-signed kind:30078 syke-roster event
    if msg_type == "peer/roster":
        roster_evt_json = payload.get("roster_event_json")
        try:
            verify_roster_event(str(roster_evt_json or ""), expected_owner_hex=expected_owner_lc)
        except ValueError as exc:
            raise EnvelopeValidationError(f"Invalid owner-signed peer/roster: {exc}") from exc

    # Anti-Echo Invariant (INV-1): peer/note MUST be strictly 1-hop first-party observations
    if msg_type == "peer/note":
        if hop_count != 1:
            raise EnvelopeValidationError(f"Refused multi-hop peer/note (hop_count={hop_count})")
        origin_dev = str(payload.get("origin_device") or "").lower().strip()
        if origin_dev and origin_dev != sender_lc:
            raise EnvelopeValidationError("Refused rebroadcast peer/note (origin_device != sender)")
        if payload.get("no_rebroadcast") is False:
            raise EnvelopeValidationError("Refused peer/note with no_rebroadcast=False")

    # Security Gate: control/action MUST be strictly 1-hop direct from a verified paired device
    # (never forwarded across hops).
    if msg_type == "control/action":
        if hop_count != 1:
            raise EnvelopeValidationError(
                f"Refused multi-hop control/action (hop_count={hop_count})"
            )
        if any(pk != sender_lc for pk in visited):
            raise EnvelopeValidationError(
                "Refused forwarded control/action (unexpected visited_pubkeys)"
            )

    return ValidatedEnvelope(
        sender_pubkey=sender_lc,
        sender_name=sender_name,
        envelope_id=env_id,
        msg_type=msg_type,
        wire_type=wire_type,
        proto=str(proto),
        sent_at=sent_at,
        ttl_s=ttl_s,
        hop_count=hop_count,
        visited_pubkeys=visited,
        payload=payload,
    )
