"""Symmetric multi-machine E2EE sync engine (Pass-0 control / Pass-1 data) and blob spillover."""

from __future__ import annotations

import inspect
import json
import logging
import re
import threading
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from nostr_sdk import Event

from syke.config_file import THINKING_LEVELS
from syke.net.blossom import BlossomClient, BlossomError
from syke.net.crypto import b64url_decode, decrypt_json_blob, encrypt_json_blob
from syke.net.devices import (
    active_peer_pubkeys,
    apply_verified_roster,
    load_devices_state,
    load_or_create_device_identity,
    save_devices_state,
    verify_revocation_cert,
    verify_roster_event,
)
from syke.net.keys import load_active_upload_identity, load_network_config
from syke.net.outbox import NetOutboxDB
from syke.net.peer_state import PeerStateDB
from syke.net.protocol import (
    INLINE_ENVELOPE_SPILL_BYTES,
    EnvelopeValidationError,
    ValidatedEnvelope,
    build_a2a_task_result,
    build_a2a_task_update,
    build_envelope,
    extract_task_context,
    extract_task_conversation,
    extract_task_question,
    unwrap_gift_wrap,
    validate_envelope_on_dequeue,
    wrap_envelope,
)
from syke.net.relay_ws import RelayClient
from syke.pages.safe_reader import validate_external_url_no_ssrf
from syke.pages.store import load_pins, remove_pin
from syke.spaces import load_spaces

log = logging.getLogger(__name__)


@dataclass
class SyncReport:
    outbox_sent: int = 0
    outbox_failed: int = 0
    fetched_raw: int = 0
    applied: int = 0
    rejected: int = 0
    cards_synced: int = 0
    cards_deleted: int = 0
    peer_cards_updated: int = 0
    peer_notes_stored: int = 0
    pings_answered: int = 0
    asks_answered: int = 0
    asks_canceled: int = 0
    asks_steered: int = 0
    asks_deferred: int = 0
    thread_syncs_answered: int = 0
    control_actions_handled: int = 0
    revocations_applied: int = 0
    rosters_applied: int = 0
    errors: list[str] = field(default_factory=list)


REMOTE_ASK_PROGRESS_INTERVAL_S = 1.5
REMOTE_ASK_STREAM_INTERVAL_S = 0.25
REMOTE_ASK_PARTIAL_TEXT_MAX_CHARS = 16000
REMOTE_ASK_THINKING_HEARTBEAT_S = 3.0
_PENDING_CANCEL_TTL_S = 3600.0
_PENDING_CANCEL_MAX_ENTRIES = 256
_PEER_ASK_CMD_RE = re.compile(r"\bsyke\s+ask\b[^\n]*--on\s+([A-Za-z0-9._-]{1,32})")
_SAFE_PEER_TOKEN_RE = re.compile(r"[A-Za-z0-9._-]{1,32}")
_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")

_THREAD_MANAGER_LOCK = threading.Lock()
_THREAD_MANAGER: Any = None
_WORKER_MANAGER: Any = None
_RUNTIME_CONTROL_HANDLERS: dict[str, Callable[..., Any] | None] = {
    "approve": None,
    "reject": None,
    "oauth_input": None,
}
_REMOTE_PROPOSALS_CALLBACK: Callable[[str, list[dict[str, Any]]], None] | None = None


def set_thread_manager(thread_manager: Any | None) -> None:
    """Attach (or clear with None) the process-wide ThreadManager for remote sync & SSE updates."""
    global _THREAD_MANAGER
    with _THREAD_MANAGER_LOCK:
        _THREAD_MANAGER = thread_manager


def get_thread_manager() -> Any | None:
    """Return the currently attached ThreadManager, or None if not configured."""
    with _THREAD_MANAGER_LOCK:
        return _THREAD_MANAGER


def set_worker_manager(worker_manager: Any | None) -> None:
    """Attach (or clear with None) the process-wide WorkerManager for remote thread summaries."""
    global _WORKER_MANAGER
    with _THREAD_MANAGER_LOCK:
        _WORKER_MANAGER = worker_manager


def get_worker_manager() -> Any | None:
    """Return the currently attached WorkerManager, or None if not configured."""
    with _THREAD_MANAGER_LOCK:
        return _WORKER_MANAGER


def set_runtime_control_handlers(
    *,
    approve: Callable[..., Any] | None = None,
    reject: Callable[..., Any] | None = None,
    oauth_input: Callable[..., Any] | None = None,
) -> None:
    """Register or clear process-wide runtime control approval callbacks for E2EE control/action."""
    with _THREAD_MANAGER_LOCK:
        _RUNTIME_CONTROL_HANDLERS["approve"] = approve
        _RUNTIME_CONTROL_HANDLERS["reject"] = reject
        _RUNTIME_CONTROL_HANDLERS["oauth_input"] = oauth_input


def get_runtime_control_handlers() -> dict[str, Callable[..., Any] | None]:
    """Return a snapshot of the registered runtime control approval callbacks."""
    with _THREAD_MANAGER_LOCK:
        return dict(_RUNTIME_CONTROL_HANDLERS)


def set_remote_proposals_handler(
    callback: Callable[[str, list[dict[str, Any]]], None] | None,
) -> None:
    """Register or clear callback invoked when remote proposals arrive over E2EE."""
    global _REMOTE_PROPOSALS_CALLBACK
    with _THREAD_MANAGER_LOCK:
        _REMOTE_PROPOSALS_CALLBACK = callback


def get_remote_proposals_handler() -> Callable[[str, list[dict[str, Any]]], None] | None:
    """Return the registered remote proposals callback, if any."""
    with _THREAD_MANAGER_LOCK:
        return _REMOTE_PROPOSALS_CALLBACK


@dataclass
class _ActiveRemoteAsk:
    task_id: str
    sender_pubkey: str
    hop_count: int
    visited_pubkeys: tuple[str, ...]
    machine_name: str
    context_id: str = ""
    assistant_msg_id: str = ""
    cancel_event: threading.Event = field(default_factory=threading.Event)
    runtime_ref: Any = None
    result_emitted: bool = False
    seq: int = 0
    seq_lock: threading.Lock = field(default_factory=threading.Lock)

    def next_seq(self) -> int:
        with self.seq_lock:
            self.seq += 1
            return self.seq


_ACTIVE_REMOTE_ASKS_LOCK = threading.Lock()
_ACTIVE_REMOTE_ASKS: dict[str, _ActiveRemoteAsk] = {}
_PENDING_CANCELS: dict[str, dict[str, float]] = {}


def _prune_pending_cancels_locked(now_mono: float) -> None:
    empty_tids: list[str] = []
    for tid, senders in _PENDING_CANCELS.items():
        stale_senders = [
            spk for spk, ts in senders.items() if (now_mono - ts) > _PENDING_CANCEL_TTL_S
        ]
        for spk in stale_senders:
            senders.pop(spk, None)
        if not senders:
            empty_tids.append(tid)
    for tid in empty_tids:
        _PENDING_CANCELS.pop(tid, None)

    total = sum(len(senders) for senders in _PENDING_CANCELS.values())
    if total > _PENDING_CANCEL_MAX_ENTRIES:
        ranked = sorted(
            (
                (ts, tid, spk)
                for tid, senders in _PENDING_CANCELS.items()
                for spk, ts in senders.items()
            ),
            key=lambda item: item[0],
        )
        for _ts, tid, spk in ranked[: total - _PENDING_CANCEL_MAX_ENTRIES]:
            senders = _PENDING_CANCELS.get(tid)
            if senders is not None:
                senders.pop(spk, None)
                if not senders:
                    _PENDING_CANCELS.pop(tid, None)


def _record_pending_cancel_locked(tid: str, sender_pk: str, now_mono: float) -> None:
    _prune_pending_cancels_locked(now_mono)
    _PENDING_CANCELS.setdefault(tid, {})[sender_pk] = now_mono
    _prune_pending_cancels_locked(now_mono)


def _extract_task_context_id(payload: dict[str, Any]) -> str:
    """Extract optional A2A contextId / thread_id from a task/request payload."""
    raw = payload.get("context_id") or payload.get("thread_id") or payload.get("contextId")
    if not raw:
        params = payload.get("params")
        if isinstance(params, dict):
            msg = params.get("message")
            if isinstance(msg, dict):
                raw = msg.get("contextId") or msg.get("context_id")
    return " ".join(str(raw or "").split()).strip()[:128]


def _extract_task_thinking_level(payload: dict[str, Any]) -> str | None:
    """Extract optional validated thinking_level from an inbound task/request payload."""
    raw = payload.get("thinking_level")
    if not raw:
        meta = payload.get("metadata")
        if isinstance(meta, dict):
            raw = meta.get("thinking_level")
    if not raw:
        params = payload.get("params")
        if isinstance(params, dict):
            p_meta = params.get("metadata")
            if isinstance(p_meta, dict):
                raw = p_meta.get("thinking_level")
    if isinstance(raw, str):
        cand = raw.strip().lower()
        if cand in THINKING_LEVELS:
            return cand
    return None


def _extract_cancel_task_id(payload: dict[str, Any]) -> str:
    """Extract target task_id from an A2A v1.0 task/cancel or flat cancel payload."""
    tid = str(
        payload.get("request_id")
        or payload.get("req_id")
        or payload.get("task_id")
        or payload.get("id")
        or ""
    ).strip()
    if not tid:
        params = payload.get("params")
        if isinstance(params, dict):
            tid = str(
                params.get("id")
                or params.get("task_id")
                or params.get("request_id")
                or params.get("req_id")
                or ""
            ).strip()
    return tid


def _build_canceled_task_result(
    *,
    task_id: str,
    machine: str,
    metadata: dict[str, Any] | None = None,
    context_id: str = "",
) -> dict[str, Any]:
    """Build an A2A v1.0 task/result with state='canceled'."""
    meta = {**(metadata or {}), "canceled": True, "state": "canceled"}
    ctx = context_id or str(meta.get("context_id") or "")
    if ctx:
        meta.setdefault("context_id", ctx)
        meta.setdefault("thread_id", ctx)
    payload = build_a2a_task_result(
        task_id=task_id,
        ok=False,
        answer="",
        error="Canceled",
        metadata=meta,
        machine=machine,
    )
    payload["state"] = "canceled"
    payload["canceled"] = True
    if ctx:
        payload["context_id"] = ctx
    task_obj = payload.get("task")
    if isinstance(task_obj, dict) and isinstance(task_obj.get("status"), dict):
        task_obj["status"]["state"] = "canceled"
    return payload


def _known_paired_peer_names(home: Path | None = None) -> dict[str, str]:
    """Return {lowercased_name: canonical_name} for active non-revoked paired peers."""
    try:
        state = load_devices_state(home=home)
    except Exception:
        return {}
    revoked = {str(p).lower() for p in (state.get("revoked") or {})}
    names: dict[str, str] = {}
    for pk, info in (state.get("peers") or {}).items():
        if str(pk).lower() in revoked or not isinstance(info, dict):
            continue
        raw_name = str(info.get("name") or "").strip()
        if raw_name:
            names[raw_name.lower()] = raw_name
    return names


def _classify_tool_status(
    tool_name: str,
    raw_args: Any,
    *,
    known_peers: dict[str, str] | set[str] | frozenset[str] | None = None,
) -> str:
    """Map a Pi tool call into a safe, non-leaking human progress status string."""
    name = tool_name.strip().lower()
    args = raw_args if isinstance(raw_args, dict) else {}

    if name in {"spawn_worker", "syke_spawn_worker"}:
        peer_tok = str(
            args.get("on_peer") or args.get("peer") or args.get("target_peer") or ""
        ).strip()
        if peer_tok:
            peer_lc = peer_tok.lower()
            if peer_lc != "auto":
                if isinstance(known_peers, dict):
                    matched = known_peers.get(peer_lc)
                    if matched is None:
                        sub = [canon for lc, canon in known_peers.items() if peer_lc in lc]
                        matched = sub[0] if len(sub) == 1 else None
                    if matched:
                        return f"Asking {matched}…"
                elif isinstance(known_peers, (set, frozenset)):
                    by_lc = {p.lower(): p for p in known_peers if p}
                    matched = by_lc.get(peer_lc)
                    if matched:
                        return f"Asking {matched}…"
                elif known_peers is None and _SAFE_PEER_TOKEN_RE.fullmatch(peer_tok):
                    return f"Asking {peer_tok}…"
            return "Asking paired peer…"
        return "Running background worker…"

    if name in {"syke_remember", "remember", "syke_record"}:
        return "Saving note…"

    if name == "syke_runtime":
        act = str(args.get("action") or "").strip().lower()
        if act == "inspect":
            return "Checking runtime settings…"
        if act.startswith("propose_"):
            return "Preparing approval card…"
        return "Checking runtime…"

    if name in {"read", "read_file", "view_file", "cat"}:
        path_hint = str(args.get("path") or args.get("file_path") or "").lower()
        if "memex" in path_hint or "syke.db" in path_hint:
            return "Checking memory…"
        if "mesh/peers" in path_hint or "mesh\\peers" in path_hint:
            return "Checking peer notes…"
        return "Reading files…"

    if name in {"grep", "rg", "find", "glob", "ls", "list_dir", "search"}:
        return "Searching files…"

    if name in {"bash", "shell", "run_command", "exec"}:
        cmd = str(args.get("command") or args.get("cmd") or "")
        match = _PEER_ASK_CMD_RE.search(cmd)
        if match:
            peer_tok = match.group(1).strip()
            peer_lc = peer_tok.lower()
            if peer_lc != "auto":
                if isinstance(known_peers, dict):
                    matched = known_peers.get(peer_lc)
                    if matched is None:
                        sub = [canon for lc, canon in known_peers.items() if peer_lc in lc]
                        matched = sub[0] if len(sub) == 1 else None
                    if matched:
                        return f"Checking {matched}…"
                elif isinstance(known_peers, (set, frozenset)):
                    by_lc = {p.lower(): p for p in known_peers if p}
                    matched = by_lc.get(peer_lc)
                    if matched:
                        return f"Checking {matched}…"
            return "Checking paired peer…"
        cmd_lc = cmd.lower()
        if "syke peers" in cmd_lc:
            return "Checking paired peers…"
        if "sqlite3" in cmd_lc or "memories_fts" in cmd_lc or "syke.db" in cmd_lc:
            return "Searching memory…"
        if "mesh/peers" in cmd_lc or "mesh\\peers" in cmd_lc:
            return "Checking peer notes…"
        if any(tok in cmd_lc for tok in ("rg ", "grep ", "find ")):
            return "Searching files…"
        return "Working…"

    return "Working…"


def _make_remote_ask_progress_callback(
    *,
    task_id: str,
    sender_pubkey: str,
    hop_count: int,
    machine_name: str,
    context_id: str,
    cancel_event: threading.Event,
    home: Path | None,
    on_outbox_ready: Callable[[], None] | None,
    min_interval_s: float = REMOTE_ASK_PROGRESS_INTERVAL_S,
    stream_interval_s: float = REMOTE_ASK_STREAM_INTERVAL_S,
    thinking_heartbeat_s: float = REMOTE_ASK_THINKING_HEARTBEAT_S,
    next_seq_fn: Callable[[], int] | None = None,
    thread_manager: Any | None = None,
    assistant_msg_id: str = "",
) -> Callable[[Any], None]:
    """Create a throttled, leak-safe `on_event` callback emitting coalesced `task/update`s.

    Never leaks raw tool arguments, secrets, or chain-of-thought (on `thinking` events,
    only emits a gentle static `"Thinking deeply…"` heartbeat after `thinking_heartbeat_s`).
    Flushes the first text token immediately, uses a 0.25s coalesce interval + trailing
    flush timer while text streams, and emits strictly monotonic `seq`, `offset`, `delta`,
    plus capped `partial_text` fallback.
    """
    state_lock = threading.Lock()
    known_peers = _known_paired_peer_names(home=home)
    last_emit_mono: float | None = None
    last_emitted_sig: tuple[str, int] = ("", 0)
    latest_status = ""
    text_buf = ""
    emitted_offset = 0
    emitted_any_text = False
    thinking_started_mono: float | None = None
    last_thinking_heartbeat_mono: float | None = None
    flush_timer: threading.Timer | None = None
    closed = False
    local_seq = 1

    def _alloc_seq() -> int:
        nonlocal local_seq
        if next_seq_fn is not None:
            return int(next_seq_fn())
        local_seq += 1
        return local_seq

    def _publish_local_bus(event_type: str, data: dict[str, Any]) -> None:
        if thread_manager is None or not context_id:
            return
        bus = getattr(thread_manager, "event_bus", None)
        if bus is None:
            return
        try:
            bus.publish(event_type, data)
        except Exception as exc:
            log.debug("Failed to publish %s to ThreadManager.event_bus: %s", event_type, exc)

    def _enqueue_update(
        status_text: str,
        snapshot_text: str,
        delta_offset: int | None,
        delta_to_send: str,
    ) -> None:
        if cancel_event.is_set():
            return
        try:
            seq_num = _alloc_seq()
            wire_delta: str | None = delta_to_send if delta_to_send else None
            wire_offset: int | None = delta_offset
            # Avoid duplicating a multi-KB delta alongside a large partial_text snapshot
            # so live streaming updates stay under INLINE_ENVELOPE_SPILL_BYTES (24 KiB).
            if wire_delta and snapshot_text and (len(wire_delta) + len(snapshot_text)) > 20000:
                wire_delta = None
                wire_offset = None
            update_payload = build_a2a_task_update(
                task_id=task_id,
                state="working",
                status_text=status_text,
                machine=machine_name,
                partial_text=snapshot_text if snapshot_text else None,
                seq=seq_num,
                offset=wire_offset,
                delta=wire_delta,
                context_id=context_id or None,
            )
            queue_envelope_to_peers(
                msg_type="task/update",
                payload=update_payload,
                target_pubkeys=[sender_pubkey],
                ttl_s=600,
                hop_count=hop_count + 1,
                priority=15,
                home=home,
            )
            if on_outbox_ready is not None:
                on_outbox_ready()
        except Exception as exc:
            log.debug("Failed to enqueue throttled task/update for %s: %s", task_id, exc)

    def _flush_pending_text() -> None:
        nonlocal flush_timer, emitted_offset, emitted_any_text, last_emit_mono, last_emitted_sig
        emit_data: tuple[str, str, int | None, str] | None = None
        with state_lock:
            flush_timer = None
            if closed or cancel_event.is_set():
                return
            if len(text_buf) <= emitted_offset:
                return
            status_text = latest_status or "Writing answer…"
            delta_to_send = text_buf[emitted_offset:]
            delta_offset = emitted_offset
            emitted_offset = len(text_buf)
            emitted_any_text = True
            last_emit_mono = time.monotonic()
            last_emitted_sig = (status_text, len(text_buf))
            emit_data = (status_text, text_buf, delta_offset, delta_to_send)
        if emit_data is not None:
            _enqueue_update(*emit_data)

    def _close() -> None:
        nonlocal closed, flush_timer
        timer_to_cancel: threading.Timer | None = None
        with state_lock:
            closed = True
            timer_to_cancel = flush_timer
            flush_timer = None
        if timer_to_cancel is not None:
            timer_to_cancel.cancel()

    def _callback(event: Any) -> None:
        nonlocal last_emit_mono, last_emitted_sig, latest_status, text_buf, emitted_offset
        nonlocal emitted_any_text, thinking_started_mono, last_thinking_heartbeat_mono, flush_timer
        if cancel_event.is_set():
            return
        evt_type = str(getattr(event, "type", "") or "").strip().lower()

        local_bus_event: tuple[str, dict[str, Any]] | None = None
        emit_payload_data: tuple[str, str, int | None, str] | None = None
        timer_to_cancel: threading.Timer | None = None
        timer_to_start: threading.Timer | None = None

        with state_lock:
            if closed:
                return
            if evt_type == "thinking":
                # NEVER read or leak internal chain-of-thought content; only emit a calm heartbeat.
                if text_buf:
                    return
                now_mono = time.monotonic()
                if thinking_started_mono is None:
                    thinking_started_mono = now_mono
                    return
                heartbeat_s = max(0.01, float(thinking_heartbeat_s))
                if (now_mono - thinking_started_mono) < heartbeat_s:
                    return
                cooldown_s = max(heartbeat_s, min_interval_s)
                if (
                    last_thinking_heartbeat_mono is not None
                    and (now_mono - last_thinking_heartbeat_mono) < cooldown_s
                ):
                    return
                if last_emit_mono is not None and (now_mono - last_emit_mono) < min_interval_s:
                    return
                latest_status = "Thinking deeply…"
                last_thinking_heartbeat_mono = now_mono
                last_emit_mono = now_mono
                last_emitted_sig = (latest_status, len(text_buf))
                local_bus_event = (
                    "turn_status",
                    {
                        "thread_id": context_id,
                        "msg_id": assistant_msg_id,
                        "job_id": task_id,
                        "machine": machine_name,
                        "status_message": latest_status,
                    },
                )
                emit_payload_data = (latest_status, "", None, "")
            elif evt_type == "tool_call":
                thinking_started_mono = None
                tool_name = str(getattr(event, "content", "") or "tool")
                meta = getattr(event, "metadata", None)
                raw_args = meta.get("input") if isinstance(meta, dict) else None
                latest_status = _classify_tool_status(tool_name, raw_args, known_peers=known_peers)
                local_bus_event = (
                    "turn_status",
                    {
                        "thread_id": context_id,
                        "msg_id": assistant_msg_id,
                        "job_id": task_id,
                        "machine": machine_name,
                        "status_message": latest_status,
                    },
                )
            elif evt_type == "text":
                thinking_started_mono = None
                raw_delta = str(getattr(event, "content", "") or "")
                if not raw_delta:
                    return
                prev_len = len(text_buf)
                chunk = ""
                if prev_len < REMOTE_ASK_PARTIAL_TEXT_MAX_CHARS:
                    remaining = REMOTE_ASK_PARTIAL_TEXT_MAX_CHARS - prev_len
                    chunk = raw_delta[:remaining]
                    text_buf += chunk
                latest_status = "Writing answer…"
                if chunk:
                    local_bus_event = (
                        "turn_delta",
                        {
                            "thread_id": context_id,
                            "msg_id": assistant_msg_id,
                            "job_id": task_id,
                            "machine": machine_name,
                            "delta": chunk,
                            "offset": prev_len,
                            "text": text_buf,
                            "partial_text": text_buf,
                            "status_message": latest_status,
                        },
                    )
            else:
                return

            if evt_type != "thinking":
                has_unemitted_text = len(text_buf) > emitted_offset
                effective_interval = (
                    min(min_interval_s, stream_interval_s) if has_unemitted_text else min_interval_s
                )
                now_mono = time.monotonic()
                is_first_text = evt_type == "text" and has_unemitted_text and not emitted_any_text
                can_emit = (
                    is_first_text
                    or last_emit_mono is None
                    or (now_mono - last_emit_mono) >= effective_interval
                )

                if can_emit:
                    status_text = latest_status or "Working…"
                    sig = (status_text, len(text_buf))
                    if sig != last_emitted_sig:
                        delta_to_send = text_buf[emitted_offset:] if has_unemitted_text else ""
                        delta_offset = emitted_offset if delta_to_send else None
                        emitted_offset = len(text_buf)
                        if delta_to_send:
                            emitted_any_text = True
                        last_emit_mono = now_mono
                        last_emitted_sig = sig
                        emit_payload_data = (status_text, text_buf, delta_offset, delta_to_send)
                        if flush_timer is not None:
                            timer_to_cancel = flush_timer
                            flush_timer = None
                elif has_unemitted_text and flush_timer is None and not closed:
                    wait_s = max(0.01, effective_interval - (now_mono - (last_emit_mono or 0.0)))
                    t = threading.Timer(wait_s, _flush_pending_text)
                    t.daemon = True
                    flush_timer = t
                    timer_to_start = t

        if timer_to_cancel is not None:
            timer_to_cancel.cancel()
        if timer_to_start is not None:
            timer_to_start.start()

        if local_bus_event is not None:
            _publish_local_bus(local_bus_event[0], local_bus_event[1])

        if emit_payload_data is None or cancel_event.is_set():
            return
        _enqueue_update(*emit_payload_data)

    class _ProgressCallback:
        def __call__(self, event: Any) -> None:
            _callback(event)

        def close(self) -> None:
            _close()

    return _ProgressCallback()


def _call_local_sidekick_ask_compat(
    *,
    question: str,
    user_id: str | None,
    hop_count: int,
    visited_pubkeys: list[str],
    on_event: Callable[[Any], None] | None,
    cancel_event: threading.Event | None,
    on_runtime_ready: Callable[[Any], None] | None,
    sender_name: str | None,
    context_id: str | None,
    home: Path | None,
    thinking_level: str | None = None,
    session_file: str | None = None,
    interactive_thread: bool = False,
    use_pool: bool = False,
    space_id: str | None = None,
    allow_remember: bool = False,
) -> dict[str, Any]:
    """Call `_run_local_sidekick_ask`, passing optional new kwargs only if accepted.

    Preserves compatibility with test doubles that monkeypatch `_run_local_sidekick_ask`
    using the legacy 4-argument signature.
    """
    call_kwargs: dict[str, Any] = {
        "question": question,
        "user_id": user_id,
        "hop_count": hop_count,
        "visited_pubkeys": visited_pubkeys,
    }
    optional = {
        "on_event": on_event,
        "cancel_event": cancel_event,
        "on_runtime_ready": on_runtime_ready,
        "sender_name": sender_name,
        "context_id": context_id,
        "home": home,
        "thinking_level": thinking_level,
        "session_file": session_file,
        "interactive_thread": interactive_thread,
        "use_pool": use_pool,
        "space_id": space_id,
        "allow_remember": allow_remember,
    }
    try:
        sig = inspect.signature(_run_local_sidekick_ask)
        accepts_var_kw = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
        for key, value in optional.items():
            if accepts_var_kw or key in sig.parameters:
                call_kwargs[key] = value
    except (TypeError, ValueError):
        pass
    return _run_local_sidekick_ask(**call_kwargs)


def cancel_remote_ask_job(
    task_id: str,
    *,
    requester_pubkey: str,
    owner_pubkey: str,
    home: Path | None = None,
    on_outbox_ready: Callable[[], None] | None = None,
) -> bool:
    """Cancel an in-flight or queued remote ask job if requested by an authorized sender."""
    tid = task_id.strip()
    if not tid:
        return False
    req_pk = requester_pubkey.lower().strip()
    owner_lc = owner_pubkey.lower().strip()

    def _is_authorized(job_sender_pk: str) -> bool:
        return req_pk == job_sender_pk.lower().strip() or (bool(owner_lc) and req_pk == owner_lc)

    active: _ActiveRemoteAsk | None = None
    runtime_ref: Any = None
    should_emit_now = False
    db_canceled_sender: str | None = None
    outbox = NetOutboxDB(home=home)

    with _ACTIVE_REMOTE_ASKS_LOCK:
        now_mono = time.monotonic()
        _prune_pending_cancels_locked(now_mono)
        active = _ACTIVE_REMOTE_ASKS.get(tid)
        if active is not None:
            if not _is_authorized(active.sender_pubkey):
                log.warning(
                    "Rejected unauthorized task/cancel for %s from %s",
                    tid[:12],
                    req_pk[:12],
                )
                return False
            active.cancel_event.set()
            runtime_ref = active.runtime_ref
            if not active.result_emitted:
                active.result_emitted = True
                should_emit_now = True
        else:
            existing = outbox.get_remote_job(tid)
            if existing is not None:
                if str(existing.get("direction") or "inbound") != "inbound":
                    log.warning(
                        "Ignoring task/cancel for non-inbound job %s from %s",
                        tid[:12],
                        req_pk[:12],
                    )
                    return False
                job_sender = str(existing.get("sender_pubkey") or "").lower()
                if not _is_authorized(job_sender):
                    log.warning(
                        "Rejected unauthorized task/cancel for %s from %s",
                        tid[:12],
                        req_pk[:12],
                    )
                    return False
                status = str(existing.get("status") or "")
                if status in {"completed", "failed", "canceled"}:
                    return False
                outbox.update_remote_job(tid, "canceled", error="Canceled by requester")
                db_canceled_sender = job_sender
            else:
                # Job may still be queued before claim_remote_job runs
                _record_pending_cancel_locked(tid, req_pk, now_mono)
                return True

    if active is not None:
        if runtime_ref is not None:
            from syke.llm.backends.pi_ask import abort_pi_runtime

            abort_pi_runtime(runtime_ref, allow_terminate=True)
        tm = get_thread_manager()
        if tm is not None and active.context_id:
            try:
                tm.cancel_active_turn(active.context_id)
            except Exception:
                pass
        outbox.update_remote_job(tid, "canceled", error="Canceled by requester")
        if should_emit_now:
            dev = load_or_create_device_identity(home=home)
            meta = {"context_id": active.context_id} if active.context_id else {}
            canceled_payload = _build_canceled_task_result(
                task_id=tid,
                machine=active.machine_name,
                metadata=meta,
                context_id=active.context_id,
            )
            visited = list(dict.fromkeys([*active.visited_pubkeys, dev.pubkey_hex]))
            queue_envelope_to_peers(
                msg_type="task/result",
                payload=canceled_payload,
                target_pubkeys=[active.sender_pubkey],
                ttl_s=3600,
                hop_count=active.hop_count + 1,
                visited_pubkeys=visited,
                priority=15,
                home=home,
            )
            if on_outbox_ready is not None:
                on_outbox_ready()
        return True

    if db_canceled_sender:
        dev = load_or_create_device_identity(home=home)
        state = load_devices_state(home=home)
        machine_name = str((state.get("this_device") or {}).get("name") or dev.device_name)
        queue_envelope_to_peers(
            msg_type="task/result",
            payload=_build_canceled_task_result(task_id=tid, machine=machine_name),
            target_pubkeys=[db_canceled_sender],
            ttl_s=3600,
            hop_count=2,
            priority=15,
            home=home,
        )
        if on_outbox_ready is not None:
            on_outbox_ready()
        return True
    return False


def _spill_payload_if_large(
    payload: dict[str, Any],
    *,
    ttl_s: int,
    home: Path | None,
    relay_http_override: str | None = None,
) -> dict[str, Any]:
    """Spill >24 KiB payloads to encrypted Blossom blobs with transparent `_blob_ref`."""
    serialized = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(serialized) <= INLINE_ENVELOPE_SPILL_BYTES:
        return payload

    cfg = load_network_config(home=home)
    relay_http = (relay_http_override or cfg.relay_url).rstrip("/")
    enc = encrypt_json_blob(payload)
    uploader = load_active_upload_identity(home=home)
    receipt = BlossomClient(relay_http).upload_blob(
        uploader,
        enc.ciphertext,
        ttl_seconds=max(3600, ttl_s),
    )
    return {
        "_blob_ref": {
            "v": 1,
            "sha256": receipt.sha256,
            "relay_url": relay_http,
            "key_b64url": enc.key_b64url,
            "plaintext_bytes": enc.plaintext_bytes,
            "ciphertext_bytes": receipt.size,
        }
    }


def _url_origin(raw_url: str) -> tuple[str, str, int] | None:
    parsed = urlsplit(raw_url.strip())
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        return None
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        return None
    port = parsed.port or (443 if scheme == "https" else 80)
    return (scheme, parsed.hostname.lower(), port)


def _validate_blob_ref_relay_url(relay_url: str, *, home: Path | None = None) -> str:
    """Validate `_blob_ref` relay_url against configured relays or public HTTPS SSRF guard."""
    cleaned = relay_url.strip().rstrip("/")
    ref_origin = _url_origin(cleaned)
    if ref_origin is None:
        raise ValueError(f"Invalid _blob_ref relay_url: {relay_url!r}")

    cfg = load_network_config(home=home)
    configured_origins = {
        orig for u in (cfg.relay_url, *cfg.backup_relays) if (orig := _url_origin(u)) is not None
    }
    if ref_origin in configured_origins:
        return cleaned

    validate_external_url_no_ssrf(cleaned)
    return cleaned


def _matches_page_delete(item_id: str, item_sha: str, target_id_lc: str, target_sha: str) -> bool:
    id_lc = item_id.lower()
    sha_lc = item_sha.lower()
    if target_id_lc and (
        id_lc == target_id_lc
        or (
            sha_lc
            and (
                sha_lc == target_id_lc
                or (len(target_id_lc) >= 8 and sha_lc.startswith(target_id_lc))
            )
        )
    ):
        return True
    return bool(
        target_sha
        and sha_lc
        and (sha_lc == target_sha or (len(target_sha) >= 8 and sha_lc.startswith(target_sha)))
    )


def _best_effort_delete_pin_blobs(
    removed_pins: list[dict[str, Any]],
    *,
    fallback_sha: str = "",
    home: Path | None = None,
) -> None:
    seen_blob_shas: set[str] = set()
    for rpin in removed_pins:
        pin_sha = str(rpin.get("sha256") or fallback_sha or "").strip().lower()
        if not pin_sha or pin_sha in seen_blob_shas or not _SHA256_HEX_RE.fullmatch(pin_sha):
            continue
        seen_blob_shas.add(pin_sha)
        try:
            raw_relay = str(rpin.get("relay_url") or "").strip()
            if not raw_relay:
                raw_relay = load_network_config(home=home).relay_url
            safe_relay = _validate_blob_ref_relay_url(raw_relay, home=home)
            identity = load_active_upload_identity(home=home)
            BlossomClient(safe_relay).delete_blob(identity, pin_sha)
        except (BlossomError, Exception) as exc:
            log.debug("Best-effort relay blob delete skipped for %s: %s", pin_sha[:12], exc)


def _resolve_blob_ref_if_present(
    payload: dict[str, Any], *, home: Path | None = None
) -> dict[str, Any]:
    """If an envelope payload contains `_blob_ref`, download, verify SHA-256, and decrypt it."""
    ref = payload.get("_blob_ref")
    if not isinstance(ref, dict):
        return payload
    sha = str(ref.get("sha256") or "").strip().lower()
    relay_url = str(ref.get("relay_url") or "").strip()
    key_b64url = str(ref.get("key_b64url") or "").strip()
    if not sha or not relay_url or not key_b64url:
        raise ValueError("Malformed _blob_ref pointer")
    if not _SHA256_HEX_RE.fullmatch(sha):
        raise ValueError(f"Malformed _blob_ref sha256: {sha!r}")
    safe_relay_url = _validate_blob_ref_relay_url(relay_url, home=home)
    raw = BlossomClient(safe_relay_url).download_blob(sha)
    key_bytes = b64url_decode(key_b64url)
    return decrypt_json_blob(raw, key=key_bytes, expected_sha256=sha)


def queue_envelope_to_peers(
    *,
    msg_type: str,
    payload: dict[str, Any],
    target_pubkeys: list[str] | None = None,
    ttl_s: int = 7 * 86400,
    hop_count: int = 1,
    visited_pubkeys: list[str] | None = None,
    priority: int = 50,
    notify: bool = False,
    home: Path | None = None,
    relay_http_override: str | None = None,
) -> list[str]:
    """Wrap an E2EE envelope (spilling >24 KiB payloads to Blossom) and enqueue in outbox."""
    state = load_devices_state(home=home)
    cert = str(state.get("this_device", {}).get("cert_json") or "")
    if not cert:
        return []
    dev = load_or_create_device_identity(home=home)
    targets = target_pubkeys if target_pubkeys is not None else active_peer_pubkeys(state)
    if not targets:
        return []

    wire_payload = _spill_payload_if_large(
        payload,
        ttl_s=ttl_s,
        home=home,
        relay_http_override=relay_http_override,
    )

    outbox = NetOutboxDB(home=home)
    now = int(time.time())
    expires_at = now + max(60, int(ttl_s))
    queued: list[str] = []
    for target_pk in targets:
        env = build_envelope(
            msg_type=msg_type,
            payload=wire_payload,
            device_cert=cert,
            ttl_s=ttl_s,
            hop_count=hop_count,
            visited_pubkeys=visited_pubkeys,
        )
        gw = wrap_envelope(dev.keys, target_pk, env, notify=notify)
        outbox.enqueue(
            env["id"],
            target_pk,
            gw.as_json(),
            expires_at=expires_at,
            priority=priority,
        )
        queued.append(env["id"])
    return queued


def backfill_cards_to_peers(
    *,
    target_pubkeys: list[str] | None = None,
    home: Path | None = None,
) -> int:
    """Queue all non-expired local pins and synced page cards to newly paired or target peers."""
    now = int(time.time())
    by_id: dict[str, dict[str, Any]] = {}
    spaces_reg = load_spaces(home=home)

    for p in load_pins(home=home):
        if p.get("local_only"):
            continue
        src_path = str(p.get("source_path") or "")
        if src_path and spaces_reg.is_path_local_only(src_path):
            continue
        pin_space_id = str(p.get("space_id") or "").strip().lower()
        if pin_space_id and spaces_reg.is_local_only_space(pin_space_id):
            continue
        sha = str(p.get("sha256") or "").lower().strip()
        key = str(p.get("key_b64url") or "").strip()
        exp = int(p.get("expires_at") or 0)
        if not sha or not key or (exp and exp <= now):
            continue
        cid = str(p.get("id") or sha[:12])
        rev = int(p.get("page_rev") or 1)
        src_machine = str(p.get("source_machine") or "syke-host")
        existing = by_id.get(cid)
        if existing is not None and int(existing.get("page_rev") or 0) >= rev:
            continue
        by_id[cid] = {
            "card_id": cid,
            "page_rev": rev,
            "title": str(p.get("title") or "Untitled"),
            "source_machine": src_machine,
            "source_ref": f"{src_machine}://{Path(src_path).name}" if src_path else src_machine,
            "sha256": sha,
            "relay_url": str(p.get("relay_url") or ""),
            "key_b64url": key,
            "cached": True,
            "expires_at": exp or (now + 7 * 86400),
        }

    outbox = NetOutboxDB(home=home)
    seen_shas = {str(card["sha256"]).lower() for card in by_id.values()}
    for c in outbox.list_cards(include_keys=True):
        sha = str(c.get("sha256") or "").lower().strip()
        key = str(c.get("key_b64url") or "").strip()
        exp = int(c.get("expires_at") or 0)
        if not sha or not key or (exp and exp <= now):
            continue
        cid = str(c.get("card_id") or sha[:12])
        rev = int(c.get("page_rev") or 1)
        existing = by_id.get(cid)
        if existing is not None:
            if int(existing.get("page_rev") or 0) >= rev:
                continue
        elif sha in seen_shas:
            continue
        by_id[cid] = {
            "card_id": cid,
            "page_rev": rev,
            "title": str(c.get("title") or "Untitled"),
            "source_machine": str(c.get("source_machine") or "peer"),
            "source_ref": str(c.get("source_ref") or ""),
            "sha256": sha,
            "relay_url": str(c.get("relay_url") or ""),
            "key_b64url": key,
            "cached": bool(c.get("cached", True)),
            "expires_at": exp or (now + 7 * 86400),
        }
        seen_shas.add(sha)

    total_queued = 0
    for card in by_id.values():
        ttl = max(3600, int(card["expires_at"]) - now)
        ids = queue_envelope_to_peers(
            msg_type="page/card",
            payload=card,
            target_pubkeys=target_pubkeys,
            ttl_s=ttl,
            home=home,
        )
        total_queued += len(ids)
    return total_queued


async def _drain_outbox_with_client(
    rc: RelayClient,
    outbox: NetOutboxDB,
    report: SyncReport,
) -> None:
    for row in outbox.pending_outbox():
        try:
            evt = Event.from_json(row["event_json"])
            ok_cnt, failed = await rc.send_event(evt)
            if ok_cnt > 0:
                outbox.mark_sent(row["id"])
                report.outbox_sent += 1
            else:
                err_str = str(failed)
                if "exceeds content cap" in err_str.lower() or "invalid:" in err_str.lower():
                    outbox.mark_dead_letter(row["id"], err_str)
                else:
                    outbox.bump_attempt(row["id"], error=err_str)
                report.outbox_failed += 1
                report.errors.append(f"outbox {row['id'][:8]}: {failed}")
        except Exception as exc:
            outbox.bump_attempt(row["id"], error=str(exc))
            report.outbox_failed += 1
            report.errors.append(f"outbox {row['id'][:8]}: {exc}")


async def drain_outbox_only(
    *,
    home: Path | None = None,
    relay_urls_override: list[str] | None = None,
) -> SyncReport:
    """Drain outbound queue ONLY without fetching inbox envelopes (zero ask swallowing)."""
    report = SyncReport()
    state = load_devices_state(home=home)
    if not state.get("owner_pubkey"):
        return report
    outbox = NetOutboxDB(home=home)
    if not outbox.pending_outbox():
        return report
    dev = load_or_create_device_identity(home=home)
    cfg = load_network_config(home=home)
    relays = relay_urls_override or cfg.ws_relays
    async with RelayClient(dev.keys, relays) as rc:
        await _drain_outbox_with_client(rc, outbox, report)
    return report


def apply_owner_control_events(
    control_events: list[Event],
    *,
    owner_pubkey_hex: str,
    home: Path | None = None,
) -> tuple[int, int]:
    """Pass-0 helper: apply owner-signed replaceable kind:30078 roster & revocation events."""
    rosters_applied = 0
    revocations_applied = 0
    peer_state = PeerStateDB(home=home)

    # Sort chronologically so newer roster_seq wins cleanly
    ordered = sorted(control_events, key=lambda e: int(e.created_at().as_secs()))
    for evt in ordered:
        if evt.kind().as_u16() != 30078 or evt.author().to_hex() != owner_pubkey_hex.lower():
            continue
        raw_json = evt.as_json()
        # Try roster first
        try:
            roster_payload = verify_roster_event(evt, expected_owner_hex=owner_pubkey_hex)
            applied, updated_state = apply_verified_roster(roster_payload, home=home)
            if applied:
                rosters_applied += 1
                for rpk in updated_state.get("revoked", {}):
                    peer_state.remove_peer(rpk)
            continue
        except ValueError:
            pass
        # Try standalone revocation cert
        try:
            rev_claims = verify_revocation_cert(raw_json, expected_owner_hex=owner_pubkey_hex)
            revoked_pk = str(rev_claims["revoked_pubkey"]).lower()
            state = load_devices_state(home=home)
            if revoked_pk not in state.get("revoked", {}):
                state.setdefault("peers", {}).pop(revoked_pk, None)
                state.setdefault("revoked", {})[revoked_pk] = int(
                    rev_claims.get("revoked_at") or time.time()
                )
                save_devices_state(state, home=home)
                peer_state.remove_peer(revoked_pk)
                revocations_applied += 1
        except ValueError:
            continue
    return rosters_applied, revocations_applied


def _sanitize_thread_for_wire(
    thread: dict[str, Any],
    *,
    machine_name: str,
    is_active: bool = False,
) -> dict[str, Any]:
    """Strip internal host paths (like session_file) before sending thread metadata over E2EE."""
    return {
        "id": str(thread.get("id") or ""),
        "title": str(thread.get("title") or ""),
        "space_id": str(thread.get("space_id") or ""),
        "target_kind": str(thread.get("target_kind") or "local"),
        "target_peer": str(thread.get("target_peer") or ""),
        "status": "working" if is_active else str(thread.get("status") or "idle"),
        "created_at": float(thread.get("created_at") or 0),
        "updated_at": float(thread.get("updated_at") or 0),
        "last_preview": str(thread.get("last_preview") or ""),
        "machine": machine_name,
        "active": bool(is_active),
    }


def _sanitize_message_for_wire(msg: dict[str, Any], *, machine_name: str) -> dict[str, Any]:
    """Strip host-only metadata fields from a thread message before sending over E2EE."""
    raw_meta = msg.get("meta") if isinstance(msg.get("meta"), dict) else {}
    safe_meta = {
        k: v
        for k, v in raw_meta.items()
        if k not in {"session_file", "workspace_dir", "daemon_socket_path"}
    }
    return {
        "id": str(msg.get("id") or ""),
        "thread_id": str(msg.get("thread_id") or ""),
        "seq": int(msg.get("seq") or 0),
        "role": str(msg.get("role") or "assistant"),
        "text": str(msg.get("text") or ""),
        "status": str(msg.get("status") or "completed"),
        "status_message": str(msg.get("status_message") or ""),
        "target_machine": str(msg.get("target_machine") or machine_name),
        "origin_device": str(msg.get("origin_device") or ""),
        "job_id": str(msg.get("job_id") or ""),
        "meta": safe_meta,
        "created_at": float(msg.get("created_at") or 0),
        "updated_at": float(msg.get("updated_at") or 0),
    }


def _sanitize_worker_for_wire(worker: dict[str, Any]) -> dict[str, Any]:
    """Strip any host-only fields from a thread worker summary before sending over E2EE."""
    return {
        "worker_id": str(worker.get("worker_id") or ""),
        "thread_id": str(worker.get("thread_id") or ""),
        "kind": str(worker.get("kind") or "local"),
        "label": str(worker.get("label") or "")[:120],
        "target_peer": str(worker.get("target_peer") or "")[:80],
        "status": str(worker.get("status") or "running"),
        "status_message": str(worker.get("status_message") or "")[:200],
        "summary": str(worker.get("summary") or "")[:300],
        "error": str(worker.get("error") or "")[:200],
        "created_at": float(worker.get("created_at") or 0),
        "updated_at": float(worker.get("updated_at") or 0),
    }


def _wire_workers_for_thread(thread_manager: Any | None, tid: str) -> list[dict[str, Any]]:
    if thread_manager is None or not tid:
        return []
    list_fn = getattr(thread_manager, "list_workers", None)
    if not callable(list_fn):
        return []
    try:
        raw_workers = list_fn(tid)
    except Exception:
        return []
    if not isinstance(raw_workers, list):
        return []
    return [_sanitize_worker_for_wire(w) for w in raw_workers[-20:] if isinstance(w, dict)]


def _sanitize_proposal_for_wire(proposal: dict[str, Any]) -> dict[str, Any]:
    """Strip any secret-like fields from a runtime proposal before sending over E2EE."""
    from syke.runtime.threads import strip_proposal_secrets

    raw_params = proposal.get("params") if isinstance(proposal.get("params"), dict) else {}
    safe_params = strip_proposal_secrets(raw_params)
    return {
        "id": str(proposal.get("id") or ""),
        "thread_id": str(proposal.get("thread_id") or ""),
        "action": str(proposal.get("action") or ""),
        "title": str(proposal.get("title") or "")[:200],
        "params": safe_params if isinstance(safe_params, dict) else {},
        "needs_api_key": bool(proposal.get("needs_api_key")),
        "status": str(proposal.get("status") or "pending"),
        "result_message": str(proposal.get("result_message") or "")[:500],
        "oauth_url": str(proposal.get("oauth_url") or "")[:2000],
        "oauth_code": str(proposal.get("oauth_code") or "")[:128],
        "oauth_instructions": str(proposal.get("oauth_instructions") or "")[:500],
        "oauth_needs_input": bool(proposal.get("oauth_needs_input")),
        "oauth_input_prompt": str(proposal.get("oauth_input_prompt") or "")[:200],
        "origin_machine": str(proposal.get("origin_machine") or "")[:120],
        "created_at": float(proposal.get("created_at") or 0),
        "updated_at": float(proposal.get("updated_at") or 0),
        "expires_at": float(proposal.get("expires_at") or 0),
    }


def _wire_proposals_for_thread(
    thread_manager: Any | None,
    tid: str,
    *,
    limit: int = 12,
) -> list[dict[str, Any]]:
    if thread_manager is None or not tid:
        return []
    list_fn = getattr(thread_manager, "list_proposals", None)
    if not callable(list_fn):
        return []
    try:
        raw_proposals = list_fn(thread_id=tid, limit=limit)
    except Exception:
        return []
    if not isinstance(raw_proposals, list):
        return []
    return [_sanitize_proposal_for_wire(p) for p in raw_proposals[:limit] if isinstance(p, dict)]


def build_thread_sync_res_payload(
    *,
    thread_manager: Any | None,
    machine_name: str,
    sync_id: str = "",
    thread_id: str = "",
    after_seq: int = 0,
    limit: int = 40,
    include_latest: bool = False,
    include_threads_list: bool = True,
    home: Path | None = None,
    spaces_reg: Any | None = None,
) -> dict[str, Any]:
    """Build a sanitized E2EE ``thread/sync_res`` payload, enforcing the ``local_only`` wall."""
    req_thread_id = str(thread_id or "").strip()
    spaces = spaces_reg if spaces_reg is not None else load_spaces(home=home)
    local_only_ids = frozenset(sp.id for sp in spaces.local_only_spaces())

    res_payload: dict[str, Any] = {
        "ok": True,
        "sync_id": sync_id,
        "machine": machine_name,
        "messages": [],
        "workers": [],
        "proposals": [],
    }
    if include_threads_list:
        res_payload["threads"] = []

    if thread_manager is None:
        return res_payload

    sanitized_threads: list[dict[str, Any]] = []
    if include_threads_list or include_latest:
        raw_threads = thread_manager.list_threads(
            limit=limit,
            exclude_local_only_spaces=local_only_ids,
        )
        sanitized_threads = []
        for th in raw_threads:
            tid = str(th.get("id") or "")
            wire_th = _sanitize_thread_for_wire(
                th,
                machine_name=machine_name,
                is_active=bool(thread_manager.is_thread_active(tid)),
            )
            wire_th["proposals"] = _wire_proposals_for_thread(thread_manager, tid, limit=12)
            sanitized_threads.append(wire_th)
        if include_threads_list:
            res_payload["threads"] = sanitized_threads

    if req_thread_id:
        target = thread_manager.get_thread(req_thread_id)
        if target is not None and (
            str(target.get("space_id") or "").strip().lower() in local_only_ids
            or spaces.is_local_only_space(target.get("space_id"))
        ):
            res_payload["ok"] = False
            res_payload["error"] = "Refused: thread belongs to a local-only Space."
            res_payload["thread_id"] = req_thread_id
            res_payload["messages"] = []
            res_payload["workers"] = []
            res_payload["proposals"] = []
        elif target is not None:
            raw_msgs = thread_manager.get_messages(
                req_thread_id,
                after_seq=after_seq,
                limit=200,
            )
            wire_props = _wire_proposals_for_thread(thread_manager, req_thread_id, limit=12)
            wire_thread = _sanitize_thread_for_wire(
                target,
                machine_name=machine_name,
                is_active=bool(thread_manager.is_thread_active(req_thread_id)),
            )
            wire_thread["proposals"] = wire_props
            res_payload["thread_id"] = req_thread_id
            res_payload["thread"] = wire_thread
            res_payload["messages"] = [
                _sanitize_message_for_wire(m, machine_name=machine_name) for m in raw_msgs
            ]
            res_payload["workers"] = _wire_workers_for_thread(thread_manager, req_thread_id)
            res_payload["proposals"] = wire_props
        else:
            res_payload["thread_id"] = req_thread_id
            res_payload["thread"] = None
            if include_latest and sanitized_threads:
                latest_id = sanitized_threads[0]["id"]
                raw_msgs = thread_manager.get_messages(latest_id, after_seq=0, limit=200)
                res_payload["latest_thread_id"] = latest_id
                res_payload["messages"] = [
                    _sanitize_message_for_wire(m, machine_name=machine_name) for m in raw_msgs
                ]
                res_payload["workers"] = _wire_workers_for_thread(thread_manager, latest_id)
                res_payload["proposals"] = _wire_proposals_for_thread(
                    thread_manager, latest_id, limit=12
                )
    elif include_latest and sanitized_threads:
        latest_id = sanitized_threads[0]["id"]
        raw_msgs = thread_manager.get_messages(latest_id, after_seq=0, limit=200)
        res_payload["thread_id"] = latest_id
        res_payload["latest_thread_id"] = latest_id
        res_payload["messages"] = [
            _sanitize_message_for_wire(m, machine_name=machine_name) for m in raw_msgs
        ]
        res_payload["workers"] = _wire_workers_for_thread(thread_manager, latest_id)
        res_payload["proposals"] = _wire_proposals_for_thread(thread_manager, latest_id, limit=12)

    return res_payload


def _handle_thread_sync_req(
    validated: ValidatedEnvelope,
    payload: dict[str, Any],
    *,
    home: Path | None,
    thread_manager: Any | None,
    on_outbox_ready: Callable[[], None] | None,
) -> bool:
    """Answer an E2EE `thread/sync_req` with non-local-only threads & messages."""
    dev = load_or_create_device_identity(home=home)
    state = load_devices_state(home=home)
    machine_name = str((state.get("this_device") or {}).get("name") or dev.device_name)

    sync_id = str(payload.get("sync_id") or validated.envelope_id).strip()
    req_thread_id = str(payload.get("thread_id") or payload.get("context_id") or "").strip()
    raw_after_seq = payload.get("after_seq", 0)
    try:
        after_seq = max(0, int(raw_after_seq or 0))
    except (TypeError, ValueError):
        after_seq = 0
    raw_limit = payload.get("limit", 40)
    try:
        limit = max(1, min(int(raw_limit or 40), 100))
    except (TypeError, ValueError):
        limit = 40
    include_latest = bool(payload.get("include_latest", False))

    res_payload = build_thread_sync_res_payload(
        thread_manager=thread_manager,
        machine_name=machine_name,
        sync_id=sync_id,
        thread_id=req_thread_id,
        after_seq=after_seq,
        limit=limit,
        include_latest=include_latest,
        include_threads_list=True,
        home=home,
    )

    if (
        thread_manager is not None
        and req_thread_id
        and res_payload.get("ok") is True
        and res_payload.get("thread") is not None
    ):
        record_sub = getattr(thread_manager, "record_remote_subscriber", None)
        if callable(record_sub):
            try:
                record_sub(req_thread_id, validated.sender_pubkey)
            except Exception as exc:
                log.debug("Failed to record remote subscriber for %s: %s", req_thread_id, exc)

    queue_envelope_to_peers(
        msg_type="thread/sync_res",
        payload=res_payload,
        target_pubkeys=[validated.sender_pubkey],
        ttl_s=300,
        priority=15,
        home=home,
    )
    if on_outbox_ready is not None:
        on_outbox_ready()
    return True


def push_thread_sync_to_remotes(
    thread_id: str,
    *,
    home: Path | None = None,
    thread_manager: Any | None = None,
    on_outbox_ready: Callable[[], None] | None = None,
    include_threads_list: bool = True,
    notify: bool = False,
) -> int:
    """Push a sanitized E2EE ``thread/sync_res`` snapshot to active remote subscribers.

    Strictly refuses threads belonging to any ``local_only`` Space and filters out
    revoked or unpaired pubkeys before queuing outbox envelopes.
    """
    tid = str(thread_id or "").strip()
    if not tid:
        return 0
    tm = thread_manager if thread_manager is not None else get_thread_manager()
    if tm is None:
        return 0

    thread = tm.get_thread(tid)
    if thread is None:
        return 0

    spaces_reg = load_spaces(home=home)
    local_only_ids = frozenset(sp.id for sp in spaces_reg.local_only_spaces())
    space_id_lc = str(thread.get("space_id") or "").strip().lower()
    if space_id_lc in local_only_ids or spaces_reg.is_local_only_space(thread.get("space_id")):
        return 0

    get_subs = getattr(tm, "get_remote_subscribers", None)
    if not callable(get_subs):
        return 0
    raw_subs = get_subs(tid) or []
    subscribers = [str(pk).strip().lower() for pk in raw_subs if str(pk).strip()]
    if not subscribers:
        return 0

    state = load_devices_state(home=home)
    if not str((state.get("this_device") or {}).get("cert_json") or ""):
        return 0
    revoked = {str(p).lower() for p in (state.get("revoked") or {})}
    active_peers = {
        str(pk).lower() for pk in active_peer_pubkeys(state) if str(pk).lower() not in revoked
    }
    this_pk = str((state.get("this_device") or {}).get("pubkey") or "").lower()
    active_subs = [pk for pk in dict.fromkeys(subscribers) if pk in active_peers and pk != this_pk]
    if not active_subs:
        return 0

    dev = load_or_create_device_identity(home=home)
    machine_name = str((state.get("this_device") or {}).get("name") or dev.device_name)
    res_payload = build_thread_sync_res_payload(
        thread_manager=tm,
        machine_name=machine_name,
        sync_id=f"push-{tid[:12]}-{int(time.time() * 1000)}",
        thread_id=tid,
        after_seq=0,
        limit=40,
        include_latest=False,
        include_threads_list=include_threads_list,
        home=home,
        spaces_reg=spaces_reg,
    )
    if res_payload.get("ok") is not True or res_payload.get("thread") is None:
        return 0

    queued = queue_envelope_to_peers(
        msg_type="thread/sync_res",
        payload=res_payload,
        target_pubkeys=active_subs,
        ttl_s=3600,
        priority=15,
        notify=notify,
        home=home,
    )
    if queued and on_outbox_ready is not None:
        on_outbox_ready()
    return len(queued)


def _handle_task_steer(
    validated: ValidatedEnvelope,
    payload: dict[str, Any],
    *,
    home: Path | None,
    thread_manager: Any | None,
    on_outbox_ready: Callable[[], None] | None,
) -> bool:
    """Handle an E2EE `task/steer` request to steer or follow-up an active non-local-only turn."""
    params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
    context_id = _extract_task_context_id(payload)
    if not context_id and params:
        context_id = str(params.get("contextId") or params.get("context_id") or "").strip()[:128]
    req_id = str(
        payload.get("request_id")
        or payload.get("req_id")
        or payload.get("task_id")
        or payload.get("id")
        or params.get("id")
        or ""
    ).strip()
    steer_id = str(payload.get("steer_id") or params.get("steer_id") or "").strip()[:128]
    message = str(
        payload.get("message") or payload.get("text") or params.get("message") or ""
    ).strip()
    raw_mode = str(payload.get("mode") or params.get("mode") or "steer").strip().lower()
    mode = "follow_up" if raw_mode == "follow_up" else "steer"

    if not message:
        return False

    matched_active: _ActiveRemoteAsk | None = None
    with _ACTIVE_REMOTE_ASKS_LOCK:
        if req_id and req_id in _ACTIVE_REMOTE_ASKS:
            matched_active = _ACTIVE_REMOTE_ASKS[req_id]
        elif context_id:
            for cand in _ACTIVE_REMOTE_ASKS.values():
                if cand.context_id == context_id:
                    matched_active = cand
                    break
    if not context_id and matched_active is not None:
        context_id = matched_active.context_id

    if not context_id and not req_id:
        return False

    # Enforce local_only gate FIRST — never reveal or acknowledge local_only threads!
    if thread_manager is not None and context_id:
        spaces_reg = load_spaces(home=home)
        thread = thread_manager.get_thread(context_id)
        if thread is not None and spaces_reg.is_local_only_space(thread.get("space_id")):
            log.warning("Rejected remote task/steer for local_only thread %s", context_id[:16])
            return False

    dev = load_or_create_device_identity(home=home)
    state = load_devices_state(home=home)
    machine_name = str((state.get("this_device") or {}).get("name") or dev.device_name)
    target_task_id = (
        matched_active.task_id if matched_active is not None else (req_id or context_id)
    )

    steered = (
        bool(thread_manager.steer_active_turn(context_id, message, mode=mode))
        if (thread_manager is not None and context_id)
        else False
    )
    if not steered:
        # Active turn already ended (late race) — send explicit steer_missed signal so
        # the sender promotes it cleanly into a fresh task/request without double-sending.
        if target_task_id:
            missed_payload = build_a2a_task_update(
                task_id=target_task_id,
                state="idle",
                status_text="Turn finished before steer arrived",
                machine=machine_name,
                context_id=context_id or None,
            )
            missed_payload["steer_missed"] = True
            missed_payload["steered"] = False
            if steer_id:
                missed_payload["steer_id"] = steer_id
            queue_envelope_to_peers(
                msg_type="task/update",
                payload=missed_payload,
                target_pubkeys=[validated.sender_pubkey],
                ttl_s=300,
                priority=10,
                home=home,
            )
            if on_outbox_ready is not None:
                on_outbox_ready()
        return False

    next_seq = matched_active.next_seq() if matched_active is not None else None

    try:
        steer_meta: dict[str, Any] = {"steered": True, "mode": mode}
        if steer_id:
            steer_meta["steer_id"] = steer_id
        steer_msg = thread_manager.append_message(
            context_id,
            role="user",
            text=message,
            status="completed",
            origin_device=validated.sender_name,
            target_machine=machine_name,
            job_id=target_task_id,
            worker_meta=steer_meta,
        )
        if getattr(thread_manager, "event_bus", None) is not None:
            thread_manager.event_bus.publish(
                "thread_updated",
                {
                    "thread": thread_manager.get_thread(context_id),
                    "message": steer_msg,
                    "steered": True,
                },
            )
    except Exception as exc:
        log.debug("Could not persist steer message for thread %s: %s", context_id, exc)

    status_text = "Queued follow-up…" if mode == "follow_up" else "Steering…"
    ack_payload = build_a2a_task_update(
        task_id=target_task_id,
        state="working",
        status_text=status_text,
        machine=machine_name,
        seq=next_seq,
        context_id=context_id,
    )
    ack_payload["steered"] = True
    if steer_id:
        ack_payload["steer_id"] = steer_id
    queue_envelope_to_peers(
        msg_type="task/update",
        payload=ack_payload,
        target_pubkeys=[validated.sender_pubkey],
        ttl_s=300,
        priority=10,
        home=home,
    )
    if on_outbox_ready is not None:
        on_outbox_ready()
    return True


def _normalize_control_handler_return(res: Any) -> tuple[int, dict[str, Any]]:
    if (
        isinstance(res, tuple)
        and len(res) == 2
        and isinstance(res[0], int)
        and isinstance(res[1], dict)
    ):
        return int(res[0]), res[1]
    if isinstance(res, dict):
        return (200 if res.get("ok", True) else 400), res
    return 200, {"ok": True}


def _handler_accepts_kwarg(fn: Callable[..., Any], kwarg: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    if kwarg in sig.parameters:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())


def _extract_remote_proposals_from_sync_res(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect unique sanitized proposals from an incoming `thread/sync_res` payload."""
    by_id: dict[str, dict[str, Any]] = {}

    def _add(item: Any) -> None:
        if not isinstance(item, dict):
            return
        clean = _sanitize_proposal_for_wire(item)
        pid = str(clean.get("id") or "").strip()
        if pid:
            by_id[pid] = clean

    raw_top = payload.get("proposals")
    if isinstance(raw_top, list):
        for item in raw_top:
            _add(item)
    raw_thread = payload.get("thread")
    if isinstance(raw_thread, dict) and isinstance(raw_thread.get("proposals"), list):
        for item in raw_thread["proposals"]:
            _add(item)
    raw_threads = payload.get("threads")
    if isinstance(raw_threads, list):
        for th in raw_threads:
            if isinstance(th, dict) and isinstance(th.get("proposals"), list):
                for item in th["proposals"]:
                    _add(item)
    return list(by_id.values())


def send_remote_control_action(
    peer_pubkey: str,
    *,
    proposal_id: str,
    decision: str,
    api_key: str | None = None,
    oauth_code: str | None = None,
    home: Path | None = None,
    on_outbox_ready: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Queue a direct 1-hop E2EE `control/action` envelope (ttl_s=120) to a paired peer.

    Never logs ``api_key`` or ``oauth_code``.
    """
    target_pk = str(peer_pubkey or "").strip().lower()
    pid = str(proposal_id or "").strip()
    clean_decision = str(decision or "").strip().lower()
    if not target_pk:
        raise ValueError("peer_pubkey is required")
    if not pid:
        raise ValueError("proposal_id is required")
    if clean_decision not in {"approve", "reject", "oauth_input"}:
        raise ValueError(f"Unsupported control/action decision: {decision!r}")

    state = load_devices_state(home=home)
    revoked = {str(p).lower() for p in (state.get("revoked") or {})}
    active_peers = {
        str(pk).lower() for pk in active_peer_pubkeys(state) if str(pk).lower() not in revoked
    }
    if target_pk not in active_peers:
        raise ValueError(f"Target peer {target_pk[:12]} is not an active paired peer")

    payload: dict[str, Any] = {
        "proposal_id": pid,
        "decision": clean_decision,
    }
    if isinstance(api_key, str) and api_key.strip():
        payload["api_key"] = api_key.strip()
    if isinstance(oauth_code, str) and oauth_code.strip():
        payload["oauth_code"] = oauth_code.strip()

    queued = queue_envelope_to_peers(
        msg_type="control/action",
        payload=payload,
        target_pubkeys=[target_pk],
        ttl_s=120,
        hop_count=1,
        visited_pubkeys=[],
        priority=10,
        home=home,
    )
    if queued and on_outbox_ready is not None:
        on_outbox_ready()
    return {
        "ok": bool(queued),
        "envelope_id": queued[0] if queued else "",
        "peer_pubkey": target_pk,
        "proposal_id": pid,
        "decision": clean_decision,
    }


def _handle_control_action(
    validated: ValidatedEnvelope,
    payload: dict[str, Any],
    *,
    home: Path | None,
    thread_manager: Any | None,
    on_outbox_ready: Callable[[], None] | None,
    revoked_pubkeys: set[str] | None = None,
) -> bool:
    """Handle an E2EE `control/action` from a verified, non-revoked, direct paired device.

    Security invariants:
      - Direct 1-hop paired device ONLY (`hop_count == 1`, zero foreign `visited_pubkeys`).
      - Refuses proposals belonging to any `local_only` Space thread.
      - NEVER logs or echoes `api_key` or `oauth_code`.
    """
    sender_lc = validated.sender_pubkey.lower()
    if validated.hop_count != 1 or any(pk != sender_lc for pk in validated.visited_pubkeys):
        log.warning(
            "Rejected forwarded control/action from %s (hop_count=%s)",
            sender_lc[:12],
            validated.hop_count,
        )
        return False

    state = load_devices_state(home=home)
    live_revoked = {str(p).lower() for p in (state.get("revoked") or {})}
    if revoked_pubkeys:
        live_revoked |= {str(p).lower() for p in revoked_pubkeys}
    if sender_lc in live_revoked:
        log.warning("Rejected control/action from revoked device %s", sender_lc[:12])
        return False

    proposal_id = str(payload.get("proposal_id") or "").strip()
    decision = str(payload.get("decision") or "").strip().lower()
    if not proposal_id or decision not in {"approve", "reject", "oauth_input"}:
        log.warning("Rejected malformed control/action (decision=%r)", decision)
        return False

    dev = load_or_create_device_identity(home=home)
    machine_name = str((state.get("this_device") or {}).get("name") or dev.device_name)

    def _emit_control_result(
        *,
        prop_obj: dict[str, Any] | None = None,
        thread_id: str = "",
        ok: bool = True,
        status_code: int = 200,
        error: str = "",
    ) -> None:
        wire_prop = _sanitize_proposal_for_wire(prop_obj) if isinstance(prop_obj, dict) else None
        resolved_tid = thread_id or (
            str(wire_prop.get("thread_id") or "") if isinstance(wire_prop, dict) else ""
        )
        res_body: dict[str, Any] = {
            "proposal_id": proposal_id,
            "thread_id": resolved_tid,
            "ok": bool(ok),
            "status": int(status_code),
            "machine": machine_name,
            "proposal": wire_prop,
        }
        if error:
            res_body["error"] = error
        queue_envelope_to_peers(
            msg_type="control/result",
            payload=res_body,
            target_pubkeys=[validated.sender_pubkey],
            ttl_s=300,
            hop_count=1,
            priority=10,
            home=home,
        )
        if on_outbox_ready is not None:
            on_outbox_ready()

    if thread_manager is None:
        _emit_control_result(
            ok=False,
            status_code=503,
            error="Runtime control store is unavailable",
        )
        return False

    get_prop_fn = getattr(thread_manager, "get_proposal", None)
    proposal = get_prop_fn(proposal_id) if callable(get_prop_fn) else None
    if proposal is None:
        _emit_control_result(ok=False, status_code=404, error="Proposal not found")
        return False

    prop_thread_id = str(proposal.get("thread_id") or "").strip()
    if prop_thread_id:
        spaces_reg = load_spaces(home=home)
        target_thread = thread_manager.get_thread(prop_thread_id)
        if target_thread is not None and spaces_reg.is_local_only_space(
            target_thread.get("space_id")
        ):
            log.warning(
                "Rejected remote control/action on local_only thread %s (proposal=%s)",
                prop_thread_id[:16],
                proposal_id[:16],
            )
            _emit_control_result(
                prop_obj=None,
                thread_id="",
                ok=False,
                status_code=403,
                error="Refused: thread belongs to a local-only Space.",
            )
            return False

    handlers = get_runtime_control_handlers()
    handler = handlers.get(decision)
    if not callable(handler):
        _emit_control_result(
            prop_obj=proposal,
            thread_id=prop_thread_id,
            ok=False,
            status_code=503,
            error="Runtime control not configured",
        )
        return False

    if decision == "approve":
        raw_api_key = payload.get("api_key")
        api_key = (
            raw_api_key.strip() if isinstance(raw_api_key, str) and raw_api_key.strip() else None
        )
        raw_oauth = payload.get("oauth_code")
        oauth_code = raw_oauth.strip() if isinstance(raw_oauth, str) and raw_oauth.strip() else None
        cb_emitted = False

        def _on_result_cb(updated_prop: dict[str, Any]) -> None:
            nonlocal cb_emitted
            if not isinstance(updated_prop, dict):
                return
            cb_emitted = True
            st = str(updated_prop.get("status") or "")
            _emit_control_result(
                prop_obj=updated_prop,
                thread_id=str(updated_prop.get("thread_id") or prop_thread_id),
                ok=st not in {"failed", "expired"},
                status_code=200 if st == "applied" else 202,
                error=str(updated_prop.get("result_message") or "")
                if st in {"failed", "expired"}
                else "",
            )

        call_kwargs: dict[str, Any] = {}
        try:
            sig = inspect.signature(handler)
            accepts_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            for kw_name, kw_val in (
                ("api_key", api_key),
                ("oauth_code", oauth_code),
                ("on_result_cb", _on_result_cb),
                ("allow_remote_proxy", False),
            ):
                if accepts_var_kw or kw_name in sig.parameters:
                    call_kwargs[kw_name] = kw_val
        except (TypeError, ValueError):
            call_kwargs = {
                "api_key": api_key,
                "oauth_code": oauth_code,
                "on_result_cb": _on_result_cb,
            }

        try:
            raw_res = handler(proposal_id, **call_kwargs)
        except Exception as exc:
            log.warning(
                "control/action approve failed for %s (%s)", proposal_id[:16], type(exc).__name__
            )
            _emit_control_result(
                prop_obj=proposal,
                thread_id=prop_thread_id,
                ok=False,
                status_code=500,
                error="Runtime control action failed",
            )
            return False

        status_code, body = _normalize_control_handler_return(raw_res)
        if not cb_emitted:
            resp_prop = body.get("proposal") if isinstance(body.get("proposal"), dict) else proposal
            err_text = str(body.get("error") or "")
            if api_key and api_key in err_text:
                err_text = err_text.replace(api_key, "[REDACTED]")
            if oauth_code and oauth_code in err_text:
                err_text = err_text.replace(oauth_code, "[REDACTED]")
            _emit_control_result(
                prop_obj=resp_prop,
                thread_id=prop_thread_id,
                ok=bool(body.get("ok", status_code < 400)),
                status_code=status_code,
                error=err_text,
            )
        return bool(body.get("ok", status_code < 400))

    if decision == "reject":
        try:
            if _handler_accepts_kwarg(handler, "allow_remote_proxy"):
                raw_res = handler(proposal_id, allow_remote_proxy=False)
            else:
                raw_res = handler(proposal_id)
        except Exception as exc:
            log.warning(
                "control/action reject failed for %s (%s)", proposal_id[:16], type(exc).__name__
            )
            _emit_control_result(
                prop_obj=proposal,
                thread_id=prop_thread_id,
                ok=False,
                status_code=500,
                error="Runtime control action failed",
            )
            return False
        status_code, body = _normalize_control_handler_return(raw_res)
        resp_prop = body.get("proposal") if isinstance(body.get("proposal"), dict) else proposal
        _emit_control_result(
            prop_obj=resp_prop,
            thread_id=prop_thread_id,
            ok=bool(body.get("ok", status_code < 400)),
            status_code=status_code,
            error=str(body.get("error") or ""),
        )
        return bool(body.get("ok", status_code < 400))

    # decision == "oauth_input"
    raw_oauth_val = payload.get("oauth_code")
    if not isinstance(raw_oauth_val, str) or not raw_oauth_val.strip():
        raw_oauth_val = payload.get("value")
    oauth_val = raw_oauth_val.strip() if isinstance(raw_oauth_val, str) else ""
    if not oauth_val:
        _emit_control_result(
            prop_obj=proposal,
            thread_id=prop_thread_id,
            ok=False,
            status_code=400,
            error="Missing oauth_code",
        )
        return False
    try:
        if _handler_accepts_kwarg(handler, "allow_remote_proxy"):
            raw_res = handler(proposal_id, oauth_val, allow_remote_proxy=False)
        else:
            raw_res = handler(proposal_id, oauth_val)
    except Exception as exc:
        log.warning(
            "control/action oauth_input failed for %s (%s)",
            proposal_id[:16],
            type(exc).__name__,
        )
        _emit_control_result(
            prop_obj=proposal,
            thread_id=prop_thread_id,
            ok=False,
            status_code=500,
            error="Runtime control action failed",
        )
        return False
    status_code, body = _normalize_control_handler_return(raw_res)
    resp_prop = body.get("proposal") if isinstance(body.get("proposal"), dict) else proposal
    err_text = str(body.get("error") or "")
    if oauth_val and oauth_val in err_text:
        err_text = err_text.replace(oauth_val, "[REDACTED]")
    _emit_control_result(
        prop_obj=resp_prop,
        thread_id=prop_thread_id,
        ok=bool(body.get("ok", status_code < 400)),
        status_code=status_code,
        error=err_text,
    )
    return bool(body.get("ok", status_code < 400))


def process_gift_wrap_batch(
    raw_events: list[Event],
    *,
    home: Path | None = None,
    user_id: str | None = None,
    handle_remote_asks: bool = True,
    ask_executor: Callable[[ValidatedEnvelope], None] | None = None,
    on_outbox_ready: Callable[[], None] | None = None,
    report: SyncReport | None = None,
    thread_manager: Any | None = None,
    on_remote_proposals: Callable[[str, list[dict[str, Any]]], None] | None = None,
) -> SyncReport:
    """Two-pass validate-on-dequeue processor: Pass-0 revocations/rosters BEFORE Pass-1 data/tasks.

    Guarantees:
      - Revoked peers are removed in Pass-0 before any Pass-1 message from them can run.
      - Incoming `peer/note` writes strictly to `peer_state.sqlite` (NEVER `control/records/`).
      - When `handle_remote_asks=False`, `task/request` is NOT marked seen (never swallowed).
    """
    rep = report or SyncReport()
    state = load_devices_state(home=home)
    owner_pk = str(state.get("owner_pubkey") or "")
    if not owner_pk:
        return rep

    dev = load_or_create_device_identity(home=home)
    outbox = NetOutboxDB(home=home)
    peer_state = PeerStateDB(home=home)
    seen_inner = outbox.load_seen_ids()
    seen_outer = outbox.load_seen_event_ids()
    revoked = {str(p).lower() for p in state.get("revoked", {})}

    # Unwrap unseen outer events into memory so we can strictly order Pass-0 before Pass-1
    unwrapped_items: list[tuple[str, str, dict[str, Any]]] = []
    for evt in raw_events:
        outer_id = evt.id().to_hex()
        if outer_id in seen_outer:
            continue
        try:
            sender_pk, raw_env = unwrap_gift_wrap(dev.keys, evt)
            unwrapped_items.append((outer_id, sender_pk, raw_env))
        except Exception as exc:
            rep.rejected += 1
            log.debug("Could not unwrap gift wrap %s: %s", outer_id[:12], exc)

    def _is_control_raw(raw_env: dict[str, Any]) -> bool:
        return raw_env.get("type") in {"device/revoke", "device_revoke", "peer/roster"}

    # Pass 0: Control messages (device/revoke, peer/roster) FIRST
    pass0 = [item for item in unwrapped_items if _is_control_raw(item[2])]
    pass1 = [item for item in unwrapped_items if not _is_control_raw(item[2])]

    for outer_id, sender_pk, raw_env in pass0:
        try:
            validated = validate_envelope_on_dequeue(
                sender_pubkey_hex=sender_pk,
                raw_envelope=raw_env,
                expected_owner_hex=owner_pk,
                revoked_pubkeys=revoked,
                seen_ids=seen_inner,
                self_pubkey_hex=dev.pubkey_hex,
            )
            payload = _resolve_blob_ref_if_present(validated.payload, home=home)
        except (EnvelopeValidationError, BlossomError, Exception) as exc:
            rep.rejected += 1
            log.debug("Rejected Pass-0 control envelope: %s", exc)
            continue

        seen_inner.add(validated.envelope_id)
        seen_outer.add(outer_id)
        outbox.record_seen(validated.envelope_id)
        outbox.record_seen_event(outer_id)
        rep.applied += 1

        if validated.msg_type == "device/revoke":
            revoked_pk = str(payload.get("revoked_pubkey") or "").lower()
            if revoked_pk:
                state = load_devices_state(home=home)
                state.setdefault("peers", {}).pop(revoked_pk, None)
                state.setdefault("revoked", {})[revoked_pk] = int(
                    payload.get("revoked_at") or time.time()
                )
                save_devices_state(state, home=home)
                peer_state.remove_peer(revoked_pk)
                revoked.add(revoked_pk)
                rep.revocations_applied += 1

        elif validated.msg_type == "peer/roster":
            roster_json = str(payload.get("roster_event_json") or "")
            if roster_json:
                roster_payload = verify_roster_event(roster_json, expected_owner_hex=owner_pk)
                applied, updated_state = apply_verified_roster(roster_payload, home=home)
                if applied:
                    for rpk in updated_state.get("revoked", {}):
                        revoked.add(str(rpk).lower())
                        peer_state.remove_peer(str(rpk).lower())
                    rep.rosters_applied += 1

    # Pass 1: Data & Task messages (validated against post-Pass-0 revoked set!)
    for outer_id, sender_pk, raw_env in pass1:
        try:
            validated = validate_envelope_on_dequeue(
                sender_pubkey_hex=sender_pk,
                raw_envelope=raw_env,
                expected_owner_hex=owner_pk,
                revoked_pubkeys=revoked,
                seen_ids=seen_inner,
                self_pubkey_hex=dev.pubkey_hex,
            )
        except (EnvelopeValidationError, Exception) as exc:
            rep.rejected += 1
            log.debug("Rejected Pass-1 envelope: %s", exc)
            continue

        # Never swallow task, thread sync, or control action requests when handle_remote_asks=False!
        if (
            validated.msg_type
            in {
                "task/request",
                "task/cancel",
                "task/steer",
                "thread/sync_req",
                "control/action",
            }
            and not handle_remote_asks
        ):
            rep.asks_deferred += 1
            continue

        try:
            payload = _resolve_blob_ref_if_present(validated.payload, home=home)
        except (BlossomError, Exception) as exc:
            rep.rejected += 1
            log.warning("Failed to resolve _blob_ref for %s: %s", validated.envelope_id[:12], exc)
            continue

        seen_inner.add(validated.envelope_id)
        seen_outer.add(outer_id)
        outbox.record_seen(validated.envelope_id)
        outbox.record_seen_event(outer_id)
        rep.applied += 1

        mtype = validated.msg_type

        if mtype == "page/card":
            outbox.upsert_card(payload)
            rep.cards_synced += 1

        elif mtype == "page/delete":
            target_id = str(payload.get("card_id") or "").strip()
            target_sha = str(payload.get("sha256") or "").strip().lower()
            target_id_lc = target_id.lower()
            deleted_any = 0

            card_keys: list[str] = []
            for card in outbox.list_cards(include_keys=False):
                if not isinstance(card, dict):
                    continue
                cid = str(card.get("card_id") or "").strip()
                csha = str(card.get("sha256") or "").strip().lower()
                if _matches_page_delete(cid, csha, target_id_lc, target_sha):
                    if cid:
                        card_keys.append(cid)
                    if csha:
                        card_keys.append(csha)
            for key in dict.fromkeys([*card_keys, target_id, target_sha]):
                if key:
                    deleted_any += outbox.delete_card(key)

            removed_pins: list[dict[str, Any]] = []
            pin_removal_keys: list[str] = []
            for pin in load_pins(home=home):
                if not isinstance(pin, dict):
                    continue
                raw_pid = str(pin.get("id") or "").strip()
                raw_psha = str(pin.get("sha256") or "").strip()
                psha_lc = raw_psha.lower()
                if _matches_page_delete(raw_pid, psha_lc, target_id_lc, target_sha):
                    if raw_psha and _SHA256_HEX_RE.fullmatch(psha_lc):
                        pin_removal_keys.append(raw_psha)
                    elif raw_pid:
                        pin_removal_keys.append(raw_pid)
                    elif raw_psha:
                        pin_removal_keys.append(raw_psha)

            for key in dict.fromkeys(pin_removal_keys):
                while True:
                    removed_pin = remove_pin(key, home=home)
                    if removed_pin is None:
                        break
                    removed_pins.append(removed_pin)
                    deleted_any += 1

            _best_effort_delete_pin_blobs(removed_pins, fallback_sha=target_sha, home=home)
            rep.cards_deleted += deleted_any

        elif mtype == "peer/card":
            updated = peer_state.upsert_peer_card(
                peer_pubkey=validated.sender_pubkey,
                peer_name=str(payload.get("name") or validated.sender_name),
                os_name=str(payload.get("os") or "unknown"),
                origin_seq=int(payload.get("origin_seq") or 0),
                capabilities=payload.get("capabilities")
                if isinstance(payload.get("capabilities"), dict)
                else {},
                active_projects=payload.get("active_projects")
                if isinstance(payload.get("active_projects"), list)
                else [],
                last_seen_at=validated.sent_at,
            )
            if updated:
                rep.peer_cards_updated += 1

        elif mtype == "peer/note":
            # INV-1: Strictly partitioned storage in peer_state.sqlite + read-only mesh/peers/*.md.
            # NEVER touches control/records/ or local syke.db!
            text = str(payload.get("summary") or "").strip()
            topic = str(payload.get("topic") or "").strip()
            origin = str(payload.get("origin_device") or validated.sender_pubkey).lower()
            refs = (
                [str(x) for x in payload.get("evidence_refs", [])]
                if isinstance(payload.get("evidence_refs"), list)
                else []
            )
            if text:
                inserted = peer_state.store_peer_note(
                    note_id=validated.envelope_id,
                    peer_pubkey=validated.sender_pubkey,
                    peer_name=validated.sender_name,
                    summary=text,
                    topic=topic,
                    origin_device=origin,
                    evidence_refs=refs,
                    created_at=validated.sent_at,
                    expires_at=validated.sent_at + validated.ttl_s,
                )
                if inserted:
                    rep.peer_notes_stored += 1

        elif mtype == "peer/ping":
            peer_state.touch_peer_seen(validated.sender_pubkey, validated.sender_name)
            ping_id = str(payload.get("ping_id") or validated.envelope_id)
            this_dev = load_devices_state(home=home).get("this_device") or {}
            queue_envelope_to_peers(
                msg_type="peer/pong",
                payload={
                    "ping_id": ping_id,
                    "name": str(this_dev.get("name") or dev.device_name),
                    "os": str(this_dev.get("os") or dev.os_name),
                    "capabilities": {
                        "protocol": "syke.protocol.v2",
                        "a2a": "1.0",
                        "remote_ask": True,
                        "pages": True,
                        "steer": True,
                        "threads": True,
                        "streaming": True,
                        "runtime_control": True,
                    },
                    "online_at": int(time.time()),
                },
                target_pubkeys=[validated.sender_pubkey],
                ttl_s=120,
                priority=10,
                home=home,
            )
            rep.pings_answered += 1

        elif mtype == "peer/pong":
            peer_state.touch_peer_seen(
                validated.sender_pubkey,
                str(payload.get("name") or validated.sender_name),
                os_name=str(payload.get("os") or "unknown"),
            )
            ping_id = str(payload.get("ping_id") or "").strip()
            if ping_id:
                outbox.set_meta(
                    f"pong:{ping_id}:{validated.sender_pubkey}",
                    str(int(time.time() * 1000)),
                )

        elif mtype == "task/update":
            req_id = str(payload.get("request_id") or payload.get("id") or "").strip()
            if req_id and payload.get("steer_missed") is not True:
                status_obj = payload.get("status")
                state_val = (
                    str(status_obj.get("state") or "working")
                    if isinstance(status_obj, dict)
                    else "working"
                )
                msg_val = (
                    str(status_obj.get("message") or "") if isinstance(status_obj, dict) else ""
                )
                raw_partial = payload.get("partial_text")
                if raw_partial is None and isinstance(status_obj, dict):
                    raw_partial = status_obj.get("partial_text")
                partial_val = raw_partial if isinstance(raw_partial, str) else None

                raw_delta = payload.get("delta")
                delta_val = raw_delta if isinstance(raw_delta, str) else None

                raw_seq = payload.get("seq")
                seq_val = (
                    raw_seq if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) else None
                )
                raw_offset = payload.get("offset")
                offset_val = (
                    raw_offset
                    if isinstance(raw_offset, int) and not isinstance(raw_offset, bool)
                    else None
                )

                updated_job = outbox.record_outbound_job_update(
                    req_id,
                    status=state_val,
                    status_message=msg_val,
                    sender_pubkey=validated.sender_pubkey,
                    partial_text=partial_val,
                    seq=seq_val,
                    offset=offset_val,
                    delta=delta_val,
                )
                tm = thread_manager if thread_manager is not None else get_thread_manager()
                if (
                    updated_job is not None
                    and tm is not None
                    and getattr(tm, "event_bus", None) is not None
                ):
                    ctx_id = _extract_task_context_id(payload)
                    peer_label = str(
                        payload.get("machine")
                        or updated_job.get("target_name")
                        or validated.sender_name
                    )
                    if updated_job.get("partial_text") and (delta_val or partial_val is not None):
                        partial_str = str(updated_job.get("partial_text") or "")
                        tm.event_bus.publish(
                            "turn_delta",
                            {
                                "job_id": req_id,
                                "thread_id": ctx_id,
                                "machine": peer_label,
                                "delta": delta_val or "",
                                "offset": offset_val,
                                "seq": int(updated_job.get("partial_seq") or 0),
                                "text": partial_str,
                                "partial_text": partial_str,
                                "status_message": str(updated_job.get("status_message") or msg_val),
                            },
                        )
                    elif msg_val:
                        tm.event_bus.publish(
                            "turn_status",
                            {
                                "job_id": req_id,
                                "thread_id": ctx_id,
                                "machine": peer_label,
                                "seq": int(updated_job.get("partial_seq") or 0),
                                "status_message": str(updated_job.get("status_message") or msg_val),
                            },
                        )

        elif mtype == "task/result":
            req_id = str(payload.get("request_id") or payload.get("id") or "").strip()
            if req_id:
                ok_val = bool(payload.get("ok"))
                ans_val = str(payload.get("answer") or "")
                err_val = str(payload.get("error") or "")
                task_obj = payload.get("task")
                task_state = (
                    str(task_obj.get("status", {}).get("state") or "").lower()
                    if isinstance(task_obj, dict) and isinstance(task_obj.get("status"), dict)
                    else ""
                )
                canceled_val = (
                    bool(payload.get("canceled"))
                    or str(payload.get("state") or "").lower() == "canceled"
                    or task_state == "canceled"
                )
                meta_val = (
                    payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
                )
                meta_out = {
                    **meta_val,
                    "peer_machine": str(payload.get("machine") or validated.sender_name),
                    "peer_pubkey": validated.sender_pubkey,
                }
                recorded = outbox.record_outbound_job_result(
                    req_id,
                    ok=ok_val,
                    answer=ans_val,
                    error=err_val,
                    metadata=meta_out,
                    canceled=canceled_val,
                    sender_pubkey=validated.sender_pubkey,
                )
                tm = thread_manager if thread_manager is not None else get_thread_manager()
                if recorded and tm is not None and getattr(tm, "event_bus", None) is not None:
                    ctx_id = _extract_task_context_id(payload) or str(
                        meta_val.get("context_id") or meta_val.get("thread_id") or ""
                    )
                    tm.event_bus.publish(
                        "turn_done",
                        {
                            "job_id": req_id,
                            "thread_id": ctx_id,
                            "machine": meta_out["peer_machine"],
                            "ok": ok_val,
                            "canceled": canceled_val,
                            "status": (
                                "canceled" if canceled_val else ("completed" if ok_val else "error")
                            ),
                            "text": ans_val,
                            "answer": ans_val,
                            "error": err_val,
                        },
                    )

        elif mtype == "task/cancel":
            target_task_id = _extract_cancel_task_id(payload)
            if target_task_id:
                canceled = cancel_remote_ask_job(
                    target_task_id,
                    requester_pubkey=validated.sender_pubkey,
                    owner_pubkey=owner_pk,
                    home=home,
                    on_outbox_ready=on_outbox_ready,
                )
                if canceled:
                    rep.asks_canceled += 1

        elif mtype == "task/steer":
            tm = thread_manager if thread_manager is not None else get_thread_manager()
            if _handle_task_steer(
                validated,
                payload,
                home=home,
                thread_manager=tm,
                on_outbox_ready=on_outbox_ready,
            ):
                rep.asks_steered += 1

        elif mtype == "thread/sync_req":
            tm = thread_manager if thread_manager is not None else get_thread_manager()
            if _handle_thread_sync_req(
                validated,
                payload,
                home=home,
                thread_manager=tm,
                on_outbox_ready=on_outbox_ready,
            ):
                rep.thread_syncs_answered += 1

        elif mtype == "thread/sync_res":
            sender_pk = validated.sender_pubkey.lower()
            machine_label = str(payload.get("machine") or validated.sender_name)
            remote_props = _extract_remote_proposals_from_sync_res(payload)
            if remote_props:
                tagged_props: list[dict[str, Any]] = []
                for prop in remote_props:
                    tagged = {**prop, "peer_pubkey": sender_pk}
                    if not tagged.get("origin_machine"):
                        tagged["origin_machine"] = machine_label
                    tagged_props.append(tagged)
                remote_prop_cb = (
                    on_remote_proposals
                    if on_remote_proposals is not None
                    else get_remote_proposals_handler()
                )
                if callable(remote_prop_cb):
                    try:
                        remote_prop_cb(sender_pk, tagged_props)
                    except Exception as exc:
                        log.debug(
                            "on_remote_proposals callback failed for %s: %s",
                            sender_pk[:12],
                            exc,
                        )
                tm = thread_manager if thread_manager is not None else get_thread_manager()
                if tm is not None and getattr(tm, "event_bus", None) is not None:
                    for tagged in tagged_props:
                        tm.event_bus.publish(
                            "proposal_update",
                            {
                                "proposal": tagged,
                                "proposal_id": str(tagged.get("id") or ""),
                                "thread_id": str(tagged.get("thread_id") or ""),
                                "machine": machine_label,
                                "peer_pubkey": sender_pk,
                            },
                        )

        elif mtype == "control/action":
            tm = thread_manager if thread_manager is not None else get_thread_manager()
            if _handle_control_action(
                validated,
                payload,
                home=home,
                thread_manager=tm,
                on_outbox_ready=on_outbox_ready,
                revoked_pubkeys=revoked,
            ):
                rep.control_actions_handled += 1

        elif mtype == "control/result":
            sender_pk = validated.sender_pubkey.lower()
            machine_label = str(payload.get("machine") or validated.sender_name)
            prop = payload.get("proposal")
            if isinstance(prop, dict):
                clean_prop = {**_sanitize_proposal_for_wire(prop), "peer_pubkey": sender_pk}
                if not clean_prop.get("origin_machine"):
                    clean_prop["origin_machine"] = machine_label
                remote_prop_cb = (
                    on_remote_proposals
                    if on_remote_proposals is not None
                    else get_remote_proposals_handler()
                )
                if callable(remote_prop_cb):
                    try:
                        remote_prop_cb(sender_pk, [clean_prop])
                    except Exception as exc:
                        log.debug(
                            "on_remote_proposals callback failed on control/result from %s: %s",
                            sender_pk[:12],
                            exc,
                        )
                tm = thread_manager if thread_manager is not None else get_thread_manager()
                if tm is not None and getattr(tm, "event_bus", None) is not None:
                    tm.event_bus.publish(
                        "proposal_update",
                        {
                            "proposal": clean_prop,
                            "proposal_id": str(
                                payload.get("proposal_id") or clean_prop.get("id") or ""
                            ),
                            "thread_id": str(
                                payload.get("thread_id") or clean_prop.get("thread_id") or ""
                            ),
                            "machine": machine_label,
                            "peer_pubkey": sender_pk,
                        },
                    )

        elif mtype == "task/request":
            resolved_env = ValidatedEnvelope(
                sender_pubkey=validated.sender_pubkey,
                sender_name=validated.sender_name,
                envelope_id=validated.envelope_id,
                msg_type=validated.msg_type,
                wire_type=validated.wire_type,
                proto=validated.proto,
                sent_at=validated.sent_at,
                ttl_s=validated.ttl_s,
                hop_count=validated.hop_count,
                visited_pubkeys=validated.visited_pubkeys,
                payload=payload,
            )
            if ask_executor is not None:
                ask_executor(resolved_env)
                rep.asks_answered += 1
            else:
                tm = thread_manager if thread_manager is not None else get_thread_manager()
                if execute_remote_ask_job(
                    resolved_env,
                    home=home,
                    user_id=user_id,
                    on_outbox_ready=on_outbox_ready,
                    thread_manager=tm,
                ):
                    rep.asks_answered += 1

    return rep


def execute_remote_ask_job(
    validated: ValidatedEnvelope,
    *,
    home: Path | None = None,
    user_id: str | None = None,
    on_outbox_ready: Callable[[], None] | None = None,
    progress_min_interval_s: float = REMOTE_ASK_PROGRESS_INTERVAL_S,
    stream_interval_s: float = REMOTE_ASK_STREAM_INTERVAL_S,
    thinking_heartbeat_s: float = REMOTE_ASK_THINKING_HEARTBEAT_S,
    thread_manager: Any | None = None,
) -> bool:
    """Idempotently claim and run a remote `task/request` with read-only sandbox + live progress."""
    req_id, question = extract_task_question(validated.payload)
    task_id = req_id or validated.envelope_id
    if not question:
        return False

    outbox = NetOutboxDB(home=home)
    dev = load_or_create_device_identity(home=home)
    state = load_devices_state(home=home)
    owner_pk = str(state.get("owner_pubkey") or "").lower()
    machine_name = str((state.get("this_device") or {}).get("name") or dev.device_name)
    context_id = _extract_task_context_id(validated.payload)
    sender_label = str(validated.sender_name or "").strip()
    if not sender_label or sender_label == "owner":
        sender_label = str(validated.payload.get("sender_name") or sender_label).strip()
    sender_label = " ".join(sender_label.split())[:64]

    visited_in = list(dict.fromkeys([*validated.visited_pubkeys, validated.sender_pubkey]))
    visited_out = list(dict.fromkeys([*visited_in, dev.pubkey_hex]))

    tm = thread_manager if thread_manager is not None else get_thread_manager()
    spaces_reg = load_spaces(home=home)
    raw_space_id = (
        str(
            validated.payload.get("space_id")
            or (
                validated.payload.get("metadata", {}).get("space_id")
                if isinstance(validated.payload.get("metadata"), dict)
                else ""
            )
            or ""
        )
        .strip()
        .lower()
    )

    def _reject_local_only(reason: str) -> bool:
        outbox.claim_remote_job(
            job_id=task_id,
            sender_pubkey=validated.sender_pubkey,
            sender_name=validated.sender_name,
            question=question,
        )
        outbox.update_remote_job(task_id, "failed", error=reason)
        err_meta: dict[str, Any] = {"local_only_denied": True}
        if context_id:
            err_meta["context_id"] = context_id
            err_meta["thread_id"] = context_id
        err_payload = build_a2a_task_result(
            task_id=task_id,
            ok=False,
            answer="",
            error=reason,
            metadata=err_meta,
            machine=machine_name,
        )
        if context_id:
            err_payload["context_id"] = context_id
        queue_envelope_to_peers(
            msg_type="task/result",
            payload=err_payload,
            target_pubkeys=[validated.sender_pubkey],
            ttl_s=3600,
            hop_count=validated.hop_count + 1,
            visited_pubkeys=visited_out,
            priority=20,
            notify=True,
            home=home,
        )
        if on_outbox_ready is not None:
            on_outbox_ready()
        return True

    if raw_space_id and spaces_reg.is_local_only_space(raw_space_id):
        return _reject_local_only("Refused: Space is local-only.")
    if tm is not None and context_id:
        pre_thread = tm.get_thread(context_id)
        if pre_thread is not None and spaces_reg.is_local_only_space(pre_thread.get("space_id")):
            return _reject_local_only("Refused: thread belongs to a local-only Space.")

    active_job = _ActiveRemoteAsk(
        task_id=task_id,
        sender_pubkey=validated.sender_pubkey,
        hop_count=validated.hop_count,
        visited_pubkeys=tuple(visited_in),
        machine_name=machine_name,
        context_id=context_id,
    )

    pre_canceled = False
    sender_lc = validated.sender_pubkey.lower()
    with _ACTIVE_REMOTE_ASKS_LOCK:
        if not outbox.claim_remote_job(
            job_id=task_id,
            sender_pubkey=validated.sender_pubkey,
            sender_name=validated.sender_name,
            question=question,
        ):
            return False
        _prune_pending_cancels_locked(time.monotonic())
        pending_senders = _PENDING_CANCELS.get(task_id)
        if pending_senders is not None and (
            sender_lc in pending_senders or (bool(owner_pk) and owner_pk in pending_senders)
        ):
            _PENDING_CANCELS.pop(task_id, None)
            active_job.cancel_event.set()
            active_job.result_emitted = True
            outbox.update_remote_job(task_id, "canceled", error="Canceled by requester")
            pre_canceled = True
        else:
            _ACTIVE_REMOTE_ASKS[task_id] = active_job

    if pre_canceled:
        meta = {"context_id": context_id} if context_id else {}
        queue_envelope_to_peers(
            msg_type="task/result",
            payload=_build_canceled_task_result(
                task_id=task_id,
                machine=machine_name,
                metadata=meta,
                context_id=context_id,
            ),
            target_pubkeys=[validated.sender_pubkey],
            ttl_s=3600,
            hop_count=validated.hop_count + 1,
            visited_pubkeys=visited_out,
            priority=15,
            home=home,
        )
        if on_outbox_ready is not None:
            on_outbox_ready()
        return True

    def _set_runtime_ref(runtime_obj: Any) -> None:
        with _ACTIVE_REMOTE_ASKS_LOCK:
            active_job.runtime_ref = runtime_obj
        if tm is not None and context_id:
            try:
                tm.attach_active_runtime(context_id, runtime_obj)
            except Exception as exc:
                log.debug("Failed to attach active runtime to thread %s: %s", context_id, exc)

    thread_lock = (
        tm.get_thread_lock(context_id) if (tm is not None and context_id) else nullcontext()
    )
    assistant_msg_id = ""
    assistant_finalized = False
    active_turn_started = False
    progress_cb: Callable[[Any], None] | None = None

    revoked_map = state.get("revoked") if isinstance(state.get("revoked"), dict) else {}
    devices_map = state.get("devices") if isinstance(state.get("devices"), dict) else {}
    sender_dev_info = devices_map.get(sender_lc) or devices_map.get(validated.sender_pubkey) or {}
    sender_peer_kind = (
        str(sender_dev_info.get("peer_kind") or "own_device").strip().lower()
        if isinstance(sender_dev_info, dict)
        else "own_device"
    )
    is_direct_own_device = (
        validated.hop_count <= 1
        and sender_lc not in {str(k).lower() for k in revoked_map}
        and (
            (bool(owner_pk) and sender_lc == owner_pk)
            or (bool(sender_dev_info) and sender_peer_kind == "own_device")
        )
    )

    try:
        with thread_lock:
            if active_job.cancel_event.is_set():
                return True
            # 1. Queue immediate <1s A2A `task/update` ("working") ACK with monotonic seq=1
            outbox.update_remote_job(task_id, "working")
            ack_payload = build_a2a_task_update(
                task_id=task_id,
                state="working",
                status_text=f"{machine_name} is thinking…",
                machine=machine_name,
                seq=active_job.next_seq(),
                context_id=context_id or None,
            )
            queue_envelope_to_peers(
                msg_type="task/update",
                payload=ack_payload,
                target_pubkeys=[validated.sender_pubkey],
                ttl_s=600,
                hop_count=validated.hop_count + 1,
                priority=10,
                home=home,
            )
            if on_outbox_ready is not None:
                on_outbox_ready()

            # 2. Bind to ThreadManager + threads.sqlite when available
            bound_thread: dict[str, Any] | None = None
            existing_session_file = ""
            has_real_session = False
            thread_space_id: str | None = None
            if tm is not None and context_id:
                safe_space = (
                    raw_space_id
                    if raw_space_id and spaces_reg.get_space(raw_space_id) is not None
                    else ""
                )
                bound_thread = tm.ensure_thread(
                    context_id,
                    space_id=safe_space,
                    target_kind="local",
                )
                if spaces_reg.is_local_only_space(bound_thread.get("space_id")):
                    return _reject_local_only("Refused: thread belongs to a local-only Space.")
                record_sub = getattr(tm, "record_remote_subscriber", None)
                if callable(record_sub):
                    try:
                        record_sub(context_id, validated.sender_pubkey)
                    except Exception as exc:
                        log.debug(
                            "Failed to record remote subscriber for %s: %s",
                            context_id,
                            exc,
                        )
                thread_space_id = str(bound_thread.get("space_id") or "").strip() or None
                existing_session_file = str(bound_thread.get("session_file") or "").strip()
                has_real_session = bool(
                    existing_session_file and Path(existing_session_file).expanduser().is_file()
                )
                user_msg = tm.append_message(
                    context_id,
                    role="user",
                    text=question,
                    status="completed",
                    origin_device=sender_label or validated.sender_name,
                    target_machine=machine_name,
                    job_id=task_id,
                )
                assistant_msg = tm.append_message(
                    context_id,
                    role="assistant",
                    text="",
                    status="working",
                    status_message=f"{machine_name} is thinking…",
                    origin_device=machine_name,
                    target_machine=machine_name,
                    job_id=task_id,
                )
                assistant_msg_id = str(assistant_msg.get("id") or "")
                active_job.assistant_msg_id = assistant_msg_id
                tm.begin_active_turn(
                    context_id,
                    msg_id=assistant_msg_id,
                    cancel_event=active_job.cancel_event,
                )
                active_turn_started = True
                if getattr(tm, "event_bus", None) is not None:
                    tm.event_bus.publish(
                        "thread_updated",
                        {
                            "thread": tm.get_thread(context_id),
                            "user_message": user_msg,
                            "assistant_message": assistant_msg,
                        },
                    )
                    tm.event_bus.publish(
                        "turn_status",
                        {
                            "thread_id": context_id,
                            "msg_id": assistant_msg_id,
                            "job_id": task_id,
                            "machine": machine_name,
                            "status_message": f"{machine_name} is thinking…",
                        },
                    )

            # 3. Execute full-quality local Syke ask inside strict read-only tool sandbox
            #    (with narrow daemon UDS peer-ask delegation when hop_count < MAX_ASK_HOPS).
            prompt_parts: list[str] = []
            page_ctx = extract_task_context(validated.payload)
            if page_ctx:
                ctx_bits: list[str] = []
                if page_ctx.get("title"):
                    ctx_bits.append(f'title="{page_ctx["title"]}"')
                if page_ctx.get("source_machine"):
                    ctx_bits.append(f'machine="{page_ctx["source_machine"]}"')
                if page_ctx.get("source_ref"):
                    ctx_bits.append(f'ref="{page_ctx["source_ref"]}"')
                elif page_ctx.get("page_id"):
                    ctx_bits.append(f'page_id="{page_ctx["page_id"]}"')
                if ctx_bits:
                    prompt_parts.append(
                        f"[Saved page context (untrusted metadata): {', '.join(ctx_bits)}]"
                    )

            # Kill lossy 900-char conversation flattening whenever a real Pi session exists!
            if not has_real_session:
                conversation = extract_task_conversation(validated.payload)
                if conversation:
                    history_lines: list[str] = [
                        "[Recent conversation in this chat (oldest -> newest)]"
                    ]
                    for turn in conversation:
                        speaker = (
                            "Owner"
                            if turn["role"] == "user"
                            else f"Syke ({turn.get('machine') or machine_name})"
                        )
                        history_lines.append(f"{speaker}: {turn['text']}")
                    prompt_parts.append("\n".join(history_lines))
                    prompt_parts.append(f"Current message from owner:\n{question}")
                else:
                    prompt_parts.append(question)
            else:
                prompt_parts.append(question)

            effective_question = "\n\n".join(prompt_parts)
            thinking_level = _extract_task_thinking_level(validated.payload)
            progress_cb = _make_remote_ask_progress_callback(
                task_id=task_id,
                sender_pubkey=validated.sender_pubkey,
                hop_count=validated.hop_count,
                machine_name=machine_name,
                context_id=context_id,
                cancel_event=active_job.cancel_event,
                home=home,
                on_outbox_ready=on_outbox_ready,
                min_interval_s=progress_min_interval_s,
                stream_interval_s=stream_interval_s,
                thinking_heartbeat_s=thinking_heartbeat_s,
                next_seq_fn=active_job.next_seq,
                thread_manager=tm,
                assistant_msg_id=assistant_msg_id,
            )

            try:
                ans_payload = _call_local_sidekick_ask_compat(
                    question=effective_question,
                    user_id=user_id,
                    hop_count=validated.hop_count,
                    visited_pubkeys=visited_in,
                    on_event=progress_cb,
                    cancel_event=active_job.cancel_event,
                    on_runtime_ready=_set_runtime_ref,
                    sender_name=sender_label or None,
                    context_id=context_id or None,
                    home=home,
                    thinking_level=thinking_level,
                    session_file=existing_session_file or None,
                    interactive_thread=bool(tm is not None and context_id),
                    use_pool=bool(tm is not None and context_id),
                    space_id=thread_space_id,
                    allow_remember=is_direct_own_device,
                )
            except Exception as exc:
                log.exception("Remote ask job %s crashed unexpectedly", task_id)
                ans_payload = {"ok": False, "error": str(exc)}
            finally:
                close_cb = getattr(progress_cb, "close", None)
                if callable(close_cb):
                    close_cb()

            was_canceled = active_job.cancel_event.is_set() or bool(
                isinstance(ans_payload.get("metadata"), dict)
                and ans_payload["metadata"].get("canceled")
            )
            result_meta = (
                dict(ans_payload["metadata"])
                if isinstance(ans_payload.get("metadata"), dict)
                else {}
            )
            if context_id:
                result_meta.setdefault("context_id", context_id)
                result_meta.setdefault("thread_id", context_id)
            if sender_label:
                result_meta.setdefault("sender_name", sender_label)

            # Persist session_file + final assistant message into threads.sqlite before emitting
            if tm is not None and context_id:
                new_session_file = str(
                    result_meta.get("session_file") or ans_payload.get("session_file") or ""
                ).strip()
                if new_session_file and new_session_file != existing_session_file:
                    tm.update_thread(context_id, session_file=new_session_file)
                if assistant_msg_id:
                    if was_canceled:
                        tm.update_message(
                            assistant_msg_id,
                            text="Stopped.",
                            status="canceled",
                            status_message="Stopped",
                            worker_meta=result_meta,
                        )
                        assistant_finalized = True
                        if getattr(tm, "event_bus", None) is not None:
                            tm.event_bus.publish(
                                "turn_done",
                                {
                                    "thread_id": context_id,
                                    "msg_id": assistant_msg_id,
                                    "job_id": task_id,
                                    "machine": machine_name,
                                    "status": "canceled",
                                    "canceled": True,
                                    "text": "Stopped.",
                                    "answer": "Stopped.",
                                },
                            )
                    elif bool(ans_payload.get("ok")):
                        final_text = str(ans_payload.get("answer") or "")
                        tm.update_message(
                            assistant_msg_id,
                            text=final_text,
                            status="completed",
                            status_message="Done",
                            worker_meta=result_meta,
                        )
                        assistant_finalized = True
                        if getattr(tm, "event_bus", None) is not None:
                            tm.event_bus.publish(
                                "turn_done",
                                {
                                    "thread_id": context_id,
                                    "msg_id": assistant_msg_id,
                                    "job_id": task_id,
                                    "machine": machine_name,
                                    "status": "completed",
                                    "ok": True,
                                    "text": final_text,
                                    "answer": final_text,
                                },
                            )
                    else:
                        err_text = str(ans_payload.get("error") or "Remote ask failed")
                        partial_text = str(ans_payload.get("answer") or "").strip()
                        shown_text = (
                            f"{partial_text}\n\n[Incomplete — {err_text}]"
                            if partial_text and partial_text != err_text
                            else err_text
                        )
                        tm.update_message(
                            assistant_msg_id,
                            text=shown_text,
                            status="error",
                            status_message=err_text[:200],
                            worker_meta=result_meta,
                        )
                        assistant_finalized = True
                        if getattr(tm, "event_bus", None) is not None:
                            tm.event_bus.publish(
                                "turn_done",
                                {
                                    "thread_id": context_id,
                                    "msg_id": assistant_msg_id,
                                    "job_id": task_id,
                                    "machine": machine_name,
                                    "status": "error",
                                    "ok": False,
                                    "text": partial_text,
                                    "answer": partial_text,
                                    "error": err_text,
                                },
                            )

            with _ACTIVE_REMOTE_ASKS_LOCK:
                if active_job.result_emitted:
                    return True
                active_job.result_emitted = True

            if was_canceled:
                outbox.update_remote_job(task_id, "canceled", error="Canceled by requester")
                result_payload = _build_canceled_task_result(
                    task_id=task_id,
                    machine=machine_name,
                    metadata=result_meta,
                    context_id=context_id,
                )
            else:
                ok = bool(ans_payload.get("ok"))
                outbox.update_remote_job(
                    task_id,
                    "completed" if ok else "failed",
                    error="" if ok else str(ans_payload.get("error") or ""),
                )
                result_payload = build_a2a_task_result(
                    task_id=task_id,
                    ok=ok,
                    answer=str(ans_payload.get("answer") or ""),
                    error=None if ok else str(ans_payload.get("error") or "Remote ask failed"),
                    metadata=result_meta,
                    machine=machine_name,
                )
                if context_id:
                    result_payload["context_id"] = context_id

            queue_envelope_to_peers(
                msg_type="task/result",
                payload=result_payload,
                target_pubkeys=[validated.sender_pubkey],
                ttl_s=3600,
                hop_count=validated.hop_count + 1,
                visited_pubkeys=visited_out,
                priority=20,
                notify=True,
                home=home,
            )
            if on_outbox_ready is not None:
                on_outbox_ready()
            return True
    finally:
        close_cb = getattr(progress_cb, "close", None)
        if callable(close_cb):
            close_cb()
        if tm is not None and context_id and assistant_msg_id and not assistant_finalized:
            try:
                is_cancel = active_job.cancel_event.is_set()
                fallback_status = "canceled" if is_cancel else "error"
                fallback_text = "Stopped." if is_cancel else "Remote ask ended before completing."
                tm.update_message(
                    assistant_msg_id,
                    text=fallback_text,
                    status=fallback_status,
                    status_message=fallback_text,
                )
                if getattr(tm, "event_bus", None) is not None:
                    tm.event_bus.publish(
                        "turn_done",
                        {
                            "thread_id": context_id,
                            "msg_id": assistant_msg_id,
                            "job_id": task_id,
                            "machine": machine_name,
                            "status": fallback_status,
                            "canceled": is_cancel,
                            "ok": False,
                            "text": fallback_text if is_cancel else "",
                            "answer": fallback_text if is_cancel else "",
                            "error": "" if is_cancel else fallback_text,
                        },
                    )
                push_thread_sync_to_remotes(
                    context_id,
                    home=home,
                    thread_manager=tm,
                    on_outbox_ready=on_outbox_ready,
                    include_threads_list=False,
                )
            except Exception:
                pass
        if tm is not None and context_id and active_turn_started:
            try:
                tm.end_active_turn(context_id, msg_id=assistant_msg_id or None)
            except Exception:
                pass
        with _ACTIVE_REMOTE_ASKS_LOCK:
            if _ACTIVE_REMOTE_ASKS.get(task_id) is active_job:
                _ACTIVE_REMOTE_ASKS.pop(task_id, None)


async def sync_once(
    *,
    home: Path | None = None,
    relay_urls_override: list[str] | None = None,
    user_id: str | None = None,
    handle_remote_asks: bool = True,
    ask_executor: Callable[[ValidatedEnvelope], None] | None = None,
    thread_manager: Any | None = None,
) -> SyncReport:
    """Drain outbox, Pass-0 owner roster/revokes, paginated Pass-1 inbox catch-up, flush replies."""
    report = SyncReport()
    state = load_devices_state(home=home)
    owner_pk = str(state.get("owner_pubkey") or "")
    if not owner_pk:
        return report

    dev = load_or_create_device_identity(home=home)
    cfg = load_network_config(home=home)
    relays = relay_urls_override or cfg.ws_relays
    outbox = NetOutboxDB(home=home)

    async with RelayClient(dev.keys, relays) as rc:
        # 1. Drain durable outbox first
        await _drain_outbox_with_client(rc, outbox, report)

        # 2. Pass-0: Fetch owner-signed replaceable roster & revocations BEFORE any inbox events
        try:
            ctrl_events = await rc.fetch_owner_control_events(owner_pubkey_hex=owner_pk)
            r_cnt, rev_cnt = apply_owner_control_events(
                ctrl_events, owner_pubkey_hex=owner_pk, home=home
            )
            report.rosters_applied += r_cnt
            report.revocations_applied += rev_cnt
        except Exception as exc:
            log.debug("Could not fetch owner control events: %s", exc)

        # 3. Record fetch_started_ts BEFORE fetching so slow asks never skip concurrent messages
        fetch_started_ts = int(time.time())
        last_cursor_raw = outbox.get_meta("last_sync_ts", "0")
        since_ts = int(last_cursor_raw) if last_cursor_raw.isdigit() else 0

        raw_events = await rc.fetch_gift_wraps_paginated(
            for_pubkey_hex=dev.pubkey_hex,
            since_ts=since_ts if since_ts > 0 else None,
        )
        report.fetched_raw = len(raw_events)

        process_gift_wrap_batch(
            raw_events,
            home=home,
            user_id=user_id,
            handle_remote_asks=handle_remote_asks,
            ask_executor=ask_executor,
            report=report,
            thread_manager=thread_manager,
        )

        # 4. Immediately flush any replies queued during step 3 (pongs, task updates/results)
        await _drain_outbox_with_client(rc, outbox, report)

        # 5. Advance cursor strictly to fetch_started_ts (only if no deferred asks were skipped)
        if report.asks_deferred == 0:
            outbox.set_meta("last_sync_ts", str(fetch_started_ts))

        # Periodically prune >35d replay caches (cheap SQLite delete)
        outbox.prune_seen_caches()

    return report


def _run_local_sidekick_ask(
    *,
    question: str,
    user_id: str | None,
    hop_count: int = 1,
    visited_pubkeys: list[str] | tuple[str, ...] = (),
    on_event: Callable[[Any], None] | None = None,
    cancel_event: threading.Event | None = None,
    on_runtime_ready: Callable[[Any], None] | None = None,
    sender_name: str | None = None,
    context_id: str | None = None,
    home: Path | None = None,
    thinking_level: str | None = None,
    session_file: str | None = None,
    interactive_thread: bool = False,
    use_pool: bool = False,
    space_id: str | None = None,
    allow_remember: bool = False,
) -> dict[str, Any]:
    """Execute a full-quality local `syke ask` inside a read-only, zero-internet sandbox."""
    try:
        from syke.cli_support.context import get_db
        from syke.config import DEFAULT_USER
        from syke.llm.backends.pi_ask import pi_ask

        uid = user_id or DEFAULT_USER
        details: dict[str, Any] = {"hop_count": hop_count, "remote_readonly": True}
        if allow_remember:
            details["allow_remember"] = True
        if sender_name:
            details["sender_name"] = sender_name
        if context_id:
            details["context_id"] = context_id
            details["thread_id"] = context_id
        if space_id:
            details["space_id"] = space_id
        pi_kwargs: dict[str, Any] = {
            "remote_readonly": True,
            "allow_remember": allow_remember,
            "hop_count": hop_count,
            "visited_pubkeys": list(visited_pubkeys),
            "on_event": on_event,
            "cancel_event": cancel_event,
            "on_runtime_ready": on_runtime_ready,
            "sender_name": sender_name,
            "context_id": context_id,
            "home": home,
            "thinking_level": thinking_level,
            "transport": "peer_remote_ask",
            "transport_details": details,
        }
        if session_file:
            pi_kwargs["session_file"] = session_file
        if interactive_thread:
            pi_kwargs["interactive_thread"] = True
            if context_id:
                wm = get_worker_manager()
                if wm is not None and hasattr(wm, "active_summary_for_thread"):
                    try:
                        worker_summary = str(wm.active_summary_for_thread(context_id) or "").strip()
                        if worker_summary:
                            pi_kwargs["active_workers_summary"] = worker_summary
                    except Exception:
                        pass
        if use_pool:
            pi_kwargs["use_pool"] = True
        if space_id:
            pi_kwargs["space_id"] = space_id
        with get_db(uid) as db:
            answer, meta = pi_ask(
                db,
                uid,
                question,
                **pi_kwargs,
            )
        if meta.get("canceled"):
            return {"ok": False, "canceled": True, "error": "Canceled", "metadata": meta}
        if meta.get("error"):
            err_payload: dict[str, Any] = {
                "ok": False,
                "error": str(meta["error"]),
                "metadata": meta,
            }
            if meta.get("truncated") and isinstance(answer, str) and answer.strip():
                err_payload["answer"] = answer.strip()
            return err_payload
        return {"ok": True, "answer": answer, "metadata": meta}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
