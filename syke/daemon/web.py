"""Local loopback HTTP server for the Syke web UI & local APIs.

Runs inside the daemon, bound strictly to 127.0.0.1. Serves the timeline & graph
inspector (SQLite opened read-only), unified saved pages with server-side
decryption and a sealed sandbox iframe, local/peer Syke asks, and strictly
non-admin device pairing.

Threat floor: personal-machine loopback.
- Explicit 127.0.0.1 loopback bind only.
- Host + HTTP loopback Origin + Fetch Metadata (Sec-Fetch-Site/Mode) guards.
- Strict CSP + Cross-Origin-Opener-Policy on app shell and dedicated sealed CSP
  on /sandbox/frame.html; page HTML is served exclusively as JSON with nosniff.
- Per-boot random pair token + Linux session token persisted at 0600 inside
  ~/.syke/network/ (denied to all tool sandboxes); co-admin transfer is
  permanently forbidden over HTTP.
"""

from __future__ import annotations

import inspect
import json
import logging
import math
import os
import queue
import re
import secrets
import socket
import sqlite3
import sys
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, quote, urlsplit

from syke.config import ASK_MAX_PARALLEL, user_control_dir, user_syke_db_path
from syke.config_file import THINKING_LEVELS
from syke.control import get_receipt, list_receipts
from syke.daemon.daemon import LOG_PATH
from syke.db import DatabaseMaintenanceError
from syke.db_access import acquire_database_lease, maintenance_marker_path
from syke.memory.memex_history import load_accepted_memex_versions
from syke.runtime.pi_sessions import (
    find_session_by_id,
    find_session_by_name,
    list_syke_sessions_between,
)
from syke.runtime.threads import MAX_SSE_CLIENTS, ThreadManager
from syke.spaces import load_spaces

if TYPE_CHECKING:
    from syke.runtime.workers import WorkerManager

logger = logging.getLogger(__name__)

ALLOWED_HOSTS = {"localhost", "127.0.0.1", "[::1]", "::1"}
# Keep this high enough for multi-month historical timelines.
TIMELINE_MAX = 5000
LOG_LINES_MAX = 500
MAX_PAGE_HTML_BYTES = 25 * 1024 * 1024  # 25 MiB cap on resolved page HTML
PAGE_CACHE_MAX_ENTRIES = 16
PAGE_CACHE_MAX_BYTES = 32 * 1024 * 1024  # 32 MiB bounded LRU cache
LOCAL_ASK_MAX_PROMPT_CHARS = 8_000
LOCAL_ASK_MAX_PARTIAL_CHARS = 16_000
LOCAL_ASK_MAX_HISTORY_JOBS = 64
MAX_POST_BODY_BYTES = 65_536

_PAGE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{6,64}$")
_THREAD_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_PROPOSAL_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_SECRET_PAGE_KEYS = frozenset({"key", "key_b64", "key_b64url", "direct_key_url"})
_PAIR_TARGETS = frozenset({"syke", "mobile", "browser"})
_SESSION_COOKIE_NAME = "syke_session"
_LINUX_PAIR_UNLOCK_HINT = "Run syke setup web --open to unlock this local session."
_SSE_WRITE_TIMEOUT_S = 10.0
_SSE_KEEPALIVE_S = 15.0

_SSE_WORKER_JS = """"use strict";
const ports = new Set();
const EVENT_TYPES = [
  "turn_delta",
  "turn_status",
  "turn_done",
  "thread_updated",
  "thread_deleted",
  "worker_update",
  "proposal_update",
];
let es = null;
let connected = false;

function broadcast(msg) {
  for (const port of Array.from(ports)) {
    try { port.postMessage(msg); } catch (_) { ports.delete(port); }
  }
}

function ensureSource() {
  if (es || ports.size === 0) return;
  es = new EventSource("/api/events");
  es.onopen = () => { connected = true; broadcast({ type: "sse_status", connected: true }); };
  es.onerror = () => { connected = false; broadcast({ type: "sse_status", connected: false }); };
  for (const evType of EVENT_TYPES) {
    es.addEventListener(evType, (ev) => {
      let data = {};
      try { data = JSON.parse(ev.data || "{}"); } catch (_) {}
      broadcast({ type: evType, id: ev.lastEventId || "", data });
    });
  }
}

onconnect = (event) => {
  const port = event.ports[0];
  ports.add(port);
  port.onmessage = (ev) => {
    const kind = ev && ev.data && ev.data.type;
    if (kind === "close") {
      ports.delete(port);
      if (ports.size === 0 && es) { es.close(); es = null; connected = false; }
    } else if (kind === "reconnect") {
      if (es) { es.close(); es = null; connected = false; }
      ensureSource();
    }
  };
  port.start();
  port.postMessage({ type: "sse_status", connected });
  ensureSource();
};
"""


def _load_spaces_list() -> list[dict[str, Any]]:
    try:
        reg = load_spaces(home=Path.home())
        if not reg.spaces:
            fallback = load_spaces()
            if fallback.spaces:
                reg = fallback
        return [sp.to_dict() for sp in reg.spaces]
    except Exception:
        return []


@contextmanager
def _open_ro(db_path: str) -> Iterator[sqlite3.Connection]:
    """Open the free graph read-only."""
    lease = acquire_database_lease(db_path)
    try:
        marker = maintenance_marker_path(db_path)
        if marker.exists():
            raise DatabaseMaintenanceError(
                f"Syke database is unavailable during maintenance: {marker}"
            )

        uri = f"{Path(db_path).expanduser().resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()
    finally:
        lease.release()


def _iso_to_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
    except ValueError:
        return None


def _iso_to_utc_dt(s: str | None) -> datetime | None:
    dt = _iso_to_dt(s)
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _session_dir(user_id: str) -> Path:
    return user_control_dir(user_id) / "sessions"


def _operation_summary(receipt: dict[str, Any]) -> dict[str, Any]:
    """Expose operation facts without projecting ordinary graph history."""
    summary = {
        key: receipt.get(key)
        for key in (
            "id",
            "started_at",
            "completed_at",
            "status",
            "session_id",
            "error",
            "reason",
        )
        if key in receipt
    }
    memex_version = receipt.get("memex_version")
    if isinstance(memex_version, dict):
        summary["memex_version"] = {
            key: memex_version.get(key) for key in ("path", "sha256") if key in memex_version
        }
    summary["memex_updated"] = bool(receipt.get("memex_updated") or memex_version)
    return summary


def _session_trace(session: dict[str, Any], *, include_content: bool) -> dict[str, Any]:
    transcript = session.get("transcript") if include_content else []
    if not isinstance(transcript, list):
        transcript = []
    thinking = [
        block.get("thinking")
        for turn in transcript
        if isinstance(turn, dict)
        for block in turn.get("blocks", [])
        if isinstance(block, dict) and block.get("type") == "thinking"
    ]
    return {
        "session_id": session.get("id"),
        "transcript": transcript,
        "thinking": thinking,
        "tool_calls": session.get("tool_calls", []) if include_content else [],
        "tool_calls_count": int(session.get("tool_calls_count") or 0),
        "num_turns": int(session.get("num_turns") or 0),
        "output_text": session.get("output_text", "") if include_content else "",
        "error": session.get("error") or "",
        "input_tokens": int(session.get("input_tokens") or 0),
        "output_tokens": int(session.get("output_tokens") or 0),
        "cache_read_tokens": int(session.get("cache_read_tokens") or 0),
        "duration_ms": int(session.get("duration_ms") or 0),
        "cost_usd": float(session.get("cost_usd") or 0),
        "provider": session.get("provider"),
        "model": session.get("model"),
        "status": session.get("status"),
    }


def _launch_identity(control_dir: Path, run: dict[str, Any]) -> dict[str, Any]:
    """The identity text and skills of the last Pi launch before a run ended.

    A wake can restart the runtime after it starts, so the run's end is the bound.
    """
    ended = _iso_to_utc_dt(str(run.get("completed_at") or run.get("started_at") or ""))
    index = control_dir / "prompts" / "index.jsonl"
    chosen = None
    if ended is not None and index.is_file():
        for line in index.read_text(encoding="utf-8").splitlines():
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            at = _iso_to_utc_dt(str(entry.get("at") or ""))
            if at is not None and at <= ended:
                chosen = entry.get("id")
    if not chosen:
        return {"recorded": False, "files": []}
    try:
        snapshot = json.loads((control_dir / "prompts" / f"{chosen}.json").read_text("utf-8"))
    except (OSError, ValueError):
        return {"recorded": False, "files": []}
    return {"recorded": True, **snapshot}


def _latest_memex_state(
    states: list[dict[str, Any]], boundary: object
) -> tuple[int, dict[str, Any] | None]:
    """Select the latest validated MEMEX state at or before a receipt boundary."""
    boundary_dt = _iso_to_utc_dt(str(boundary or ""))
    if boundary_dt is None:
        return -1, None
    latest_index = -1
    for index, state in enumerate(states):
        state_dt = _iso_to_utc_dt(str(state.get("completed_at") or ""))
        if state_dt is None or state_dt > boundary_dt:
            break
        latest_index = index
    return latest_index, states[latest_index] if latest_index >= 0 else None


# ─── Query layer ─────────────────────────────────────────────────────────────


def query_current_graph(db_path: str, user_id: str) -> dict[str, Any]:
    """Return the current ordinary graph with no timeline boundary."""
    result: dict[str, Any] = {
        "kind": "current_graph",
        "user_id": user_id,
        "as_of": datetime.now(UTC).isoformat(),
        "db_present": Path(db_path).exists(),
        "memory_count": 0,
        "link_count": 0,
        "memories": [],
        "links": [],
    }
    if not result["db_present"]:
        return result

    try:
        with _open_ro(db_path) as conn:
            # Keep both reads on one SQLite snapshot. The current graph contains
            # current ordinary rows only, so no lifecycle or time filter belongs here.
            conn.execute("BEGIN")
            memory_rows = conn.execute(
                """SELECT id, content, created_at, updated_at
                   FROM memories
                   WHERE user_id = ?
                   ORDER BY datetime(created_at) DESC, id DESC""",
                (user_id,),
            ).fetchall()
            link_rows = conn.execute(
                """SELECT id, source_id, target_id, reason, created_at
                   FROM links
                   WHERE user_id = ?
                   ORDER BY datetime(created_at) DESC, id DESC""",
                (user_id,),
            ).fetchall()
    except sqlite3.Error as exc:
        result["error"] = str(exc)
        return result

    memories = [dict(row) for row in memory_rows]
    links = [dict(row) for row in link_rows]
    result.update(
        {
            "memory_count": len(memories),
            "link_count": len(links),
            "memories": memories,
            "links": links,
        }
    )
    return result


def query_timeline(user_id: str, end_iso: str, *, days: float) -> dict[str, Any]:
    """Return cycles + asks within (end - days, end], newest first.

    Lightweight rows only; detail is fetched per-event on click.
    """
    end_dt = _iso_to_dt(end_iso) or datetime.now(UTC)
    end_dt_utc = end_dt.astimezone(UTC) if end_dt.tzinfo is not None else end_dt.replace(tzinfo=UTC)
    start_dt = end_dt_utc - timedelta(days=days)
    start_iso = start_dt.isoformat()
    end_iso_norm = end_dt_utc.isoformat()

    events: list[dict[str, Any]] = []
    control_dir = user_control_dir(user_id)
    receipts = list_receipts(control_dir)
    memex_states = load_accepted_memex_versions(control_dir, receipts)
    versions_by_cycle = {
        str(state["cycle_id"]): state for state in memex_states if state.get("cycle_id") is not None
    }
    rows = []
    for receipt in receipts:
        display_dt = _iso_to_utc_dt(
            str(receipt.get("completed_at") or receipt.get("started_at") or "")
        )
        if display_dt is None or not (start_dt < display_dt <= end_dt_utc):
            continue
        row = dict(receipt)
        row["display_at"] = receipt.get("completed_at") or receipt.get("started_at")
        rows.append(row)
        if len(rows) >= TIMELINE_MAX:
            break
    session_start = start_dt
    for row in rows:
        cycle_started_at = _iso_to_utc_dt(str(row.get("started_at") or ""))
        if cycle_started_at is not None and cycle_started_at < session_start:
            session_start = cycle_started_at
    native_sessions = list_syke_sessions_between(
        _session_dir(user_id),
        start_at=session_start,
        end_at=end_dt_utc,
        limit=TIMELINE_MAX,
    )
    synthesis_by_cycle: dict[str, dict[str, Any]] = {}
    synthesis_by_session: dict[str, dict[str, Any]] = {}
    for session in native_sessions:
        if session.get("kind") == "synthesis":
            synthesis_by_cycle.setdefault(str(session.get("operation_id") or ""), session)
            synthesis_by_session.setdefault(str(session.get("id") or ""), session)

    for row in rows:
        _, memex_state = _latest_memex_state(memex_states, row["display_at"])
        exact_version = versions_by_cycle.get(str(row.get("id") or ""))
        session = synthesis_by_session.get(str(row.get("session_id") or ""))
        if session is None:
            session = synthesis_by_cycle.get(str(row.get("id") or ""))
        events.append(
            {
                "kind": "cycle",
                "id": row.get("id"),
                "started_at": row.get("started_at"),
                "completed_at": row.get("completed_at"),
                "display_at": row["display_at"],
                "status": row.get("status"),
                "memex_created_at": (
                    memex_state.get("completed_at") or memex_state.get("captured_at")
                    if memex_state
                    else None
                ),
                "memex_updated": bool(exact_version),
                "memex_moved": bool(exact_version),
                "duration_ms": int(session.get("duration_ms") or 0) if session else 0,
                "cost_usd": float(session.get("cost_usd") or 0) if session else 0,
                "model": session.get("model") if session else None,
                "num_turns": int(session.get("num_turns") or 0) if session else 0,
                "tool_calls_count": int(session.get("tool_calls_count") or 0) if session else 0,
                "session_id": session.get("id") if session else None,
            }
        )

    for session in native_sessions:
        if session.get("kind") != "ask":
            continue
        display_dt = _iso_to_utc_dt(session.get("completed_at") or session.get("started_at"))
        started = _iso_to_utc_dt(session.get("started_at"))
        in_window = (display_dt is not None and start_dt < display_dt <= end_dt_utc) or (
            started is not None and start_dt < started <= end_dt_utc
        )
        if not in_window:
            continue
        preview = str(session.get("output_text") or "").strip().split("\n", 1)[0][:120]
        events.append(
            {
                "kind": "ask",
                "id": session.get("operation_id"),
                "session_id": session.get("id"),
                "started_at": session.get("started_at"),
                "completed_at": session.get("completed_at"),
                "display_at": session.get("completed_at") or session.get("started_at"),
                "status": session.get("status"),
                "duration_ms": int(session.get("duration_ms") or 0),
                "cost_usd": float(session.get("cost_usd") or 0),
                "model": session.get("model"),
                "num_turns": int(session.get("num_turns") or 0),
                "tool_calls_count": int(session.get("tool_calls_count") or 0),
                "preview": preview,
            }
        )

    # Every event's display_at was parsed successfully during selection above.
    events.sort(key=lambda event: _iso_to_utc_dt(event["display_at"]), reverse=True)
    return {
        "user_id": user_id,
        "window": {"start": start_iso, "end": end_iso_norm},
        "count": len(events),
        "events": events,
    }


def query_cycle(
    user_id: str,
    cycle_id: str,
    *,
    summary: bool = False,
) -> dict[str, Any] | None:
    """Return one host receipt with accepted MEMEX history and its native session."""
    summary_mode = "memex" if summary else "full"
    control_dir = user_control_dir(user_id)
    cycle = get_receipt(control_dir, cycle_id)
    if cycle is None:
        return None
    completed_at = cycle.get("completed_at") or cycle["started_at"]
    receipts = list_receipts(control_dir)
    session_id = cycle.get("session_id")
    session = (
        find_session_by_id(
            _session_dir(user_id),
            str(session_id),
            include_transcript=summary_mode == "full",
        )
        if isinstance(session_id, str) and session_id
        else None
    )
    if session is None:
        session = find_session_by_name(
            _session_dir(user_id),
            f"syke:synthesis:{cycle_id}",
            include_transcript=summary_mode == "full",
        )
    cycle_info = _operation_summary(cycle)
    if session:
        cycle_info.update(
            {
                "duration_ms": int(session.get("duration_ms") or 0),
                "cost_usd": float(session.get("cost_usd") or 0),
                "input_tokens": int(session.get("input_tokens") or 0),
                "output_tokens": int(session.get("output_tokens") or 0),
                "cache_read_tokens": int(session.get("cache_read_tokens") or 0),
                "model": session.get("model"),
            }
        )
    memex_states = load_accepted_memex_versions(control_dir, receipts)
    current_index, current_state = _latest_memex_state(memex_states, completed_at)
    exact_version = next(
        (state for state in memex_states if state.get("cycle_id") == cycle_id),
        None,
    )
    memex_moved = exact_version is not None
    if memex_moved:
        current_state = exact_version
        current_index = memex_states.index(exact_version)
        previous_state = memex_states[current_index - 1] if current_index > 0 else None
    else:
        previous_state = current_state
    memex_content = str(current_state.get("content") or "") if current_state else ""
    memex_created_at = current_state.get("completed_at") if current_state else None
    previous_memex_content = str(previous_state.get("content") or "") if previous_state else ""
    cycle_info["memex_created_at"] = memex_created_at
    cycle_info["memex_moved"] = memex_moved
    trace = _session_trace(session, include_content=summary_mode == "full") if session else None
    return {
        "kind": "cycle",
        "summary": summary,
        "cycle": cycle_info,
        "memex": {"content": memex_content, "created_at": memex_created_at},
        "prev_memex": {"content": previous_memex_content},
        "trace": trace,
        "identity": _launch_identity(control_dir, cycle),
    }


def query_ask(
    user_id: str,
    ask_id: str,
    *,
    summary: bool = False,
) -> dict[str, Any] | None:
    """Return full detail for a single native ask session.

    Ordinary graph state is intentionally absent; the graph has its own
    boundary-free current-state endpoint.
    """
    summary_mode = "memex" if summary else "full"
    sessions = _session_dir(user_id)
    ask = find_session_by_name(
        sessions,
        f"syke:ask:{ask_id}",
        include_transcript=summary_mode == "full",
    )
    if ask is None:
        ask = find_session_by_name(
            sessions,
            f"syke:thread:{ask_id}",
            include_transcript=summary_mode == "full",
        )
    if ask is None:
        ask = find_session_by_id(
            sessions,
            ask_id,
            include_transcript=summary_mode == "full",
        )
    if ask is None or ask.get("kind") != "ask":
        return None

    transcript = ask.get("transcript") if summary_mode == "full" else []
    if not isinstance(transcript, list):
        transcript = []
    trace = _session_trace(ask, include_content=summary_mode == "full")
    return {
        "kind": "ask",
        "summary": summary,
        "ask": {
            "id": ask.get("operation_id"),
            "session_id": ask.get("id"),
            "started_at": ask.get("started_at"),
            "completed_at": ask.get("completed_at"),
            "status": ask.get("status"),
            "input_text": str(ask.get("input_text") or ""),
            "output_text": str(ask.get("output_text") or "") if summary_mode == "full" else "",
            "model": ask.get("model"),
            "num_turns": int(ask.get("num_turns") or 0),
            "duration_ms": int(ask.get("duration_ms") or 0),
            "cost_usd": float(ask.get("cost_usd") or 0),
            "input_tokens": int(ask.get("input_tokens") or 0),
            "output_tokens": int(ask.get("output_tokens") or 0),
        },
        "transcript": trace["transcript"],
        "thinking": trace["thinking"],
        "tool_calls": trace["tool_calls"],
        "identity": _launch_identity(user_control_dir(user_id), ask),
    }


def query_log_tail(lines: int) -> dict[str, Any]:
    """Tail the daemon log. Bounded, no full-file load."""
    n = min(max(lines, 1), LOG_LINES_MAX)
    if not LOG_PATH.exists():
        return {"lines": []}
    try:
        with LOG_PATH.open("rb") as fh:
            buf: deque[bytes] = deque(maxlen=n)
            for raw in fh:
                buf.append(raw.rstrip(b"\n"))
        return {"lines": [b.decode("utf-8", errors="replace") for b in buf]}
    except OSError as exc:
        return {"lines": [], "error": str(exc)}


def _provider_setup_blocker() -> dict[str, Any] | None:
    provider_id = os.getenv("SYKE_PROVIDER", "").strip()
    if not provider_id:
        try:
            from syke.pi_state import get_pi_settings_path

            settings_path = get_pi_settings_path()
            if settings_path.exists():
                settings = json.loads(settings_path.read_text(encoding="utf-8"))
                raw_provider = (
                    settings.get("defaultProvider") if isinstance(settings, dict) else None
                )
                if isinstance(raw_provider, str):
                    provider_id = raw_provider.strip()
        except (OSError, json.JSONDecodeError):
            provider_id = ""

    if provider_id:
        return None

    return {
        "kind": "provider",
        "reason": (
            "No provider configured. Run `syke setup`, `syke setup auth use <provider>`, "
            "or `syke setup auth set <provider> ... --use`."
        ),
        "next_steps": [
            "syke setup auth status",
            "syke setup auth set <provider> --api-key <KEY> --model <model> --use",
            "syke setup auth login <provider> --use",
            "syke setup --agent",
            "syke memex refresh",
        ],
    }


def query_health(db_path: str, user_id: str) -> dict[str, Any]:
    from syke.onboarding import read_onboarding_state

    info: dict[str, Any] = {
        "user_id": user_id,
        "machine_name": _this_machine_name(),
        "db_path": db_path,
        "db_present": Path(db_path).exists(),
        "now": datetime.now(UTC).isoformat(),
        "last_cycle": None,
        "last_completed_cycle": None,
        "memex_updated_at": None,
        "onboarding": read_onboarding_state(user_id),
        "setup_blocker": _provider_setup_blocker(),
    }
    receipts = list_receipts(user_control_dir(user_id))
    if receipts:
        info["last_cycle"] = _operation_summary(receipts[0])
    completed = next(
        (receipt for receipt in receipts if receipt.get("status") == "completed"),
        None,
    )
    if completed:
        info["last_completed_cycle"] = _operation_summary(completed)
    if not info["db_present"]:
        return info
    try:
        with _open_ro(db_path) as conn:
            r3 = conn.execute(
                "SELECT created_at, updated_at FROM current_memex "
                "WHERE singleton = 1 AND user_id = ?",
                (user_id,),
            ).fetchone()
            if r3:
                info["memex_updated_at"] = r3["updated_at"] or r3["created_at"]
    except sqlite3.Error as exc:
        info["error"] = str(exc)
    return info


# ─── Session token, pages, peers & sandbox helpers ──────────────────────────


def web_session_token_path(*, home: Path | None = None) -> Path:
    """Return ~/.syke/network/web-session.token (denied to all tool sandboxes)."""
    base = (home or Path.home()).expanduser().resolve()
    return base / ".syke" / "network" / "web-session.token"


def _write_web_session_token(token: str, *, home: Path | None = None) -> Path:
    path = web_session_token_path(home=home)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if sys.platform != "win32":
        os.chmod(path.parent, 0o700)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    try:
        tmp.write_text(token + "\n", encoding="utf-8")
        if sys.platform != "win32":
            os.chmod(tmp, 0o600)
        tmp.replace(path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return path


def read_web_session_token(*, home: Path | None = None) -> str | None:
    """Read the active daemon's per-boot loopback session token, if present."""
    path = web_session_token_path(home=home)
    try:
        if not path.is_file():
            return None
        val = path.read_text(encoding="utf-8").strip()
        return val or None
    except OSError:
        return None


def _format_age(ts: int, now: int) -> str:
    if ts <= 0:
        return "never"
    diff = max(0, now - ts)
    if diff < 60:
        return f"{diff}s ago"
    if diff < 3600:
        return f"{diff // 60}m ago"
    if diff < 86400:
        return f"{diff // 3600}h ago"
    return f"{diff // 86400}d ago"


def _load_devices_state_readonly(*, home: Path | None = None) -> dict[str, Any]:
    """Read ~/.syke/network/devices.json without creating or mutating any files."""
    try:
        base = (home or Path.home()).expanduser().resolve()
        path = base / ".syke" / "network" / "devices.json"
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except (OSError, ValueError, TypeError):
        pass
    return {}


def _this_machine_name(state: dict[str, Any] | None = None) -> str:
    st = state if state is not None else _load_devices_state_readonly()
    this_dev = st.get("this_device")
    if isinstance(this_dev, dict):
        name = str(this_dev.get("name") or "").strip()
        if name and name.lower() != "local":
            return name
    host = socket.gethostname().strip()
    if host.lower().endswith(".local"):
        host = host[:-6]
    host = host.split(".")[0].strip()
    return host or "syke-host"


def _viewer_asset_path(*parts: str) -> Path | None:
    pkg_asset = Path(__file__).resolve().parents[1].joinpath("viewer_assets", *parts)
    if pkg_asset.is_file():
        return pkg_asset
    dev_asset = Path(__file__).resolve().parents[2].joinpath("viewer", *parts)
    if dev_asset.is_file():
        return dev_asset
    return None


def _sandbox_frame_path() -> Path | None:
    return _viewer_asset_path("sandbox", "frame.html")


class _PageHtmlCache:
    """Thread-safe bounded LRU cache of resolved HTML pages keyed by (sha256, page_rev)."""

    def __init__(
        self,
        *,
        max_entries: int = PAGE_CACHE_MAX_ENTRIES,
        max_bytes: int = PAGE_CACHE_MAX_BYTES,
    ) -> None:
        self._max_entries = max(1, int(max_entries))
        self._max_bytes = max(1, int(max_bytes))
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple[str, int], tuple[str, int]] = OrderedDict()
        self._total_bytes = 0

    def get(self, key: tuple[str, int]) -> str | None:
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                return None
            self._entries.move_to_end(key)
            return item[0]

    def put(self, key: tuple[str, int], html: str, size_bytes: int | None = None) -> None:
        nbytes = size_bytes if size_bytes is not None else len(html.encode("utf-8"))
        if nbytes > self._max_bytes:
            return
        with self._lock:
            prev = self._entries.pop(key, None)
            if prev is not None:
                self._total_bytes -= prev[1]
            self._entries[key] = (html, nbytes)
            self._total_bytes += nbytes
            while len(self._entries) > self._max_entries or self._total_bytes > self._max_bytes:
                _, (_, evicted_bytes) = self._entries.popitem(last=False)
                self._total_bytes -= evicted_bytes

    def evict_sha256(self, sha256: str) -> int:
        target = sha256.lower().strip()
        if not target:
            return 0
        removed = 0
        with self._lock:
            keys = [k for k in self._entries if k[0].lower() == target]
            for key in keys:
                prev = self._entries.pop(key, None)
                if prev is not None:
                    self._total_bytes = max(0, self._total_bytes - prev[1])
                    removed += 1
        return removed


def query_pages(user_id: str) -> dict[str, Any]:
    """Return unified local + synced saved pages (strictly key-free)."""
    from syke.cli_commands.page import _unified_pages_list

    raw_pages = _unified_pages_list(user_id=user_id, allow_ipc_fallback=False)
    safe_pages = [
        {k: v for k, v in p.items() if k not in _SECRET_PAGE_KEYS}
        for p in raw_pages
        if isinstance(p, dict)
    ]
    return {
        "ok": True,
        "this_machine": _this_machine_name(),
        "count": len(safe_pages),
        "pages": safe_pages,
    }


def query_page_content(
    page_id: str,
    cache: _PageHtmlCache,
) -> tuple[int, dict[str, Any]]:
    """Resolve and return saved page HTML server-side (JSON only, never leaking keys)."""
    if not _PAGE_ID_RE.fullmatch(page_id):
        return 400, {"ok": False, "error": "invalid page id"}

    from syke.net.blossom import BlossomClient, BlossomError, BlossomSizeLimitError
    from syke.net.crypto import b64url_decode, decrypt_html_blob
    from syke.net.keys import load_network_config
    from syke.net.outbox import NetOutboxDB
    from syke.net.sync import _validate_blob_ref_relay_url
    from syke.pages.bundle import bundle_html_file
    from syke.pages.safe_reader import SafeReadError, SecretLeakError
    from syke.pages.store import load_pins

    now = int(time.time())
    needle_lc = page_id.lower()

    def _matches_page(item_id: str, sha: str) -> bool:
        return item_id.lower() == needle_lc or bool(
            sha and (sha == needle_lc or (len(needle_lc) >= 8 and sha.startswith(needle_lc)))
        )

    local_match: dict[str, Any] | None = None
    for pin in load_pins():
        if not isinstance(pin, dict):
            continue
        exp = int(pin.get("expires_at") or 0)
        if exp and exp <= now:
            continue
        sha = str(pin.get("sha256") or "").lower().strip()
        pid = str(pin.get("id") or sha[:12]).strip()
        if _matches_page(pid, sha):
            if local_match is None or int(pin.get("page_rev") or 1) > int(
                local_match.get("page_rev") or 1
            ):
                local_match = pin

    synced_match: dict[str, Any] | None = None
    for card in NetOutboxDB().list_cards(include_keys=True):
        if not isinstance(card, dict):
            continue
        exp = int(card.get("expires_at") or 0)
        if exp and exp <= now:
            continue
        sha = str(card.get("sha256") or "").lower().strip()
        cid = str(card.get("card_id") or sha[:12]).strip()
        if _matches_page(cid, sha):
            if synced_match is None or int(card.get("page_rev") or 0) > int(
                synced_match.get("page_rev") or 0
            ):
                synced_match = card

    selected: dict[str, Any] | None = None
    origin = "local"
    if local_match is not None and synced_match is not None:
        local_rev = int(local_match.get("page_rev") or 1)
        synced_rev = int(synced_match.get("page_rev") or 0)
        if synced_rev > local_rev:
            selected = synced_match
            origin = "synced"
        else:
            selected = local_match
            origin = "local"
    elif local_match is not None:
        selected = local_match
        origin = "local"
    elif synced_match is not None:
        selected = synced_match
        origin = "synced"

    if selected is None:
        return 404, {"ok": False, "error": "page not found"}

    sha256 = str(selected.get("sha256") or "").lower().strip()
    page_rev = int(selected.get("page_rev") or 1)
    resolved_id = str(selected.get("id") or selected.get("card_id") or page_id).strip()
    title = str(selected.get("title") or "Untitled")
    source_machine = str(selected.get("source_machine") or _this_machine_name())
    updated_at = int(selected.get("updated_at") or selected.get("created_at") or 0)

    cache_key = (sha256, page_rev)
    html: str | None = cache.get(cache_key) if sha256 else None
    is_local_only = bool(selected.get("local_only", False))

    if html is None and origin == "local":
        local_html_raw = str(selected.get("local_html_path") or "").strip()
        if local_html_raw:
            local_html_path = Path(local_html_raw).expanduser()
            try:
                if local_html_path.is_file() and not local_html_path.is_symlink():
                    if local_html_path.stat().st_size > MAX_PAGE_HTML_BYTES:
                        return 413, {"ok": False, "error": "page exceeds 25 MiB limit"}
                    html = local_html_path.read_text(encoding="utf-8")
            except OSError as exc:
                logger.debug(
                    "Local HTML cache read failed for %s: %s",
                    resolved_id,
                    exc,
                )

    if html is None and origin == "local":
        src_raw = str(selected.get("source_path") or "").strip()
        inlined_fonts = int(selected.get("inlined_external_fonts") or 0)
        if src_raw and (inlined_fonts == 0 or is_local_only):
            src_path = Path(src_raw)
            if src_path.is_file():
                try:
                    bundled = bundle_html_file(
                        src_path,
                        title=title or None,
                        inline_external_fonts=False,
                    )
                    html = bundled.html
                except (SafeReadError, SecretLeakError, OSError) as exc:
                    logger.debug(
                        "Local page bundle failed for %s; falling back to Blossom: %s",
                        resolved_id,
                        exc,
                    )

    if html is None and is_local_only:
        return 404, {"ok": False, "error": "local-only page content unavailable"}

    if html is None:
        key_b64url = str(selected.get("key_b64url") or "").strip()
        if not sha256 or not _SHA256_HEX_RE.fullmatch(sha256) or not key_b64url:
            return 404, {"ok": False, "error": "page content unavailable"}

        raw_relay = str(selected.get("relay_url") or "").strip()
        if not raw_relay:
            raw_relay = load_network_config().relay_url
        try:
            safe_relay = _validate_blob_ref_relay_url(raw_relay)
        except (ValueError, SafeReadError) as exc:
            return 403, {"ok": False, "error": f"Blocked unsafe relay_url: {exc}"}

        try:
            raw_blob = BlossomClient(safe_relay).download_blob(
                sha256, max_bytes=MAX_PAGE_HTML_BYTES
            )
        except BlossomSizeLimitError:
            return 413, {"ok": False, "error": "page exceeds 25 MiB limit"}
        except BlossomError as exc:
            return 502, {"ok": False, "error": f"Failed to fetch encrypted page: {exc}"}

        if len(raw_blob) > MAX_PAGE_HTML_BYTES:
            return 413, {"ok": False, "error": "page exceeds 25 MiB limit"}

        try:
            html, _meta = decrypt_html_blob(
                raw_blob,
                key=b64url_decode(key_b64url),
                expected_sha256=sha256,
            )
        except Exception as exc:
            return 502, {"ok": False, "error": f"Failed to decrypt page blob: {exc}"}

    html_bytes = len(html.encode("utf-8"))
    if html_bytes > MAX_PAGE_HTML_BYTES:
        return 413, {"ok": False, "error": "page exceeds 25 MiB limit"}

    if sha256:
        cache.put(cache_key, html, html_bytes)

    page_payload: dict[str, Any] = {
        "ok": True,
        "id": resolved_id,
        "page_rev": page_rev,
        "title": title,
        "origin": origin,
        "source_machine": source_machine,
        "updated_at": updated_at,
        "sha256": sha256,
        "html": html,
    }
    if is_local_only:
        page_payload["local_only"] = True
    return 200, page_payload


def delete_saved_page(
    page_id: str,
    user_id: str,
    cache: _PageHtmlCache,
    *,
    poke_net_fn: Callable[[], None] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Remove a saved page locally, evict cache, best-effort delete relay blob, and notify peers."""
    if not _PAGE_ID_RE.fullmatch(page_id):
        return 400, {"ok": False, "error": "invalid page id"}

    from syke.daemon.ipc import poke_daemon_net
    from syke.net.blossom import BlossomClient, BlossomError
    from syke.net.keys import load_active_upload_identity, load_network_config
    from syke.net.outbox import NetOutboxDB
    from syke.net.sync import _validate_blob_ref_relay_url, queue_envelope_to_peers
    from syke.pages.store import load_pins, remove_pin

    needle_lc = page_id.lower()

    def _matches_page(item_id: str, sha: str) -> bool:
        return item_id.lower() == needle_lc or bool(
            sha and (sha == needle_lc or (len(needle_lc) >= 8 and sha.startswith(needle_lc)))
        )

    all_pins = [p for p in load_pins() if isinstance(p, dict)]
    outbox = NetOutboxDB()
    all_cards = [c for c in outbox.list_cards(include_keys=False) if isinstance(c, dict)]

    local_matches: list[dict[str, Any]] = []
    for pin in all_pins:
        p_sha = str(pin.get("sha256") or "").lower().strip()
        p_id = str(pin.get("id") or p_sha[:12]).strip()
        if _matches_page(p_id, p_sha):
            local_matches.append(pin)

    synced_matches: list[dict[str, Any]] = []
    for card in all_cards:
        c_sha = str(card.get("sha256") or "").lower().strip()
        c_id = str(card.get("card_id") or c_sha[:12]).strip()
        if _matches_page(c_id, c_sha):
            synced_matches.append(card)

    if not local_matches and not synced_matches:
        return 404, {"ok": False, "error": f"No saved page matching {page_id!r}"}

    best_local = (
        max(local_matches, key=lambda p: int(p.get("page_rev") or 1)) if local_matches else None
    )
    best_synced = (
        max(synced_matches, key=lambda c: int(c.get("page_rev") or 0)) if synced_matches else None
    )
    if best_local is not None and best_synced is not None:
        if int(best_synced.get("page_rev") or 0) > int(best_local.get("page_rev") or 1):
            selected = best_synced
        else:
            selected = best_local
    else:
        selected = best_local or best_synced or {}

    sha = str(selected.get("sha256") or "").lower().strip()
    pid = str(
        selected.get("id") or selected.get("card_id") or (sha[:12] if sha else page_id)
    ).strip()
    title = str(selected.get("title") or pid)

    matched_ids_lc: set[str] = {pid.lower()} if pid else set()
    matched_shas: set[str] = {sha} if sha else set()
    for pin in local_matches:
        p_id = str(pin.get("id") or "").strip()
        p_sha = str(pin.get("sha256") or "").lower().strip()
        if p_id:
            matched_ids_lc.add(p_id.lower())
        if p_sha:
            matched_shas.add(p_sha)
    for card in synced_matches:
        c_id = str(card.get("card_id") or "").strip()
        c_sha = str(card.get("sha256") or "").lower().strip()
        if c_id:
            matched_ids_lc.add(c_id.lower())
        if c_sha:
            matched_shas.add(c_sha)

    # Remove matching pins from pins.json and cards from outbox.sqlite (NEVER touch source_path!).
    pin_keys: list[str] = []
    for pin in all_pins:
        raw_id = str(pin.get("id") or "").strip()
        raw_sha = str(pin.get("sha256") or "").strip()
        p_sha_lc = raw_sha.lower()
        if (raw_id and raw_id.lower() in matched_ids_lc) or (p_sha_lc and p_sha_lc in matched_shas):
            if p_sha_lc:
                matched_shas.add(p_sha_lc)
            if raw_sha and _SHA256_HEX_RE.fullmatch(p_sha_lc):
                pin_keys.append(raw_sha)
            if raw_id:
                pin_keys.append(raw_id)

    card_keys: list[str] = []
    for card in all_cards:
        raw_cid = str(card.get("card_id") or "").strip()
        c_sha_lc = str(card.get("sha256") or "").lower().strip()
        if (raw_cid and raw_cid.lower() in matched_ids_lc) or (
            c_sha_lc and c_sha_lc in matched_shas
        ):
            if c_sha_lc:
                matched_shas.add(c_sha_lc)
                card_keys.append(c_sha_lc)
            if raw_cid:
                card_keys.append(raw_cid)

    for key in dict.fromkeys(pin_keys):
        while remove_pin(key) is not None:
            pass
    for key in dict.fromkeys([*card_keys, pid, *matched_shas]):
        if key:
            outbox.delete_card(key)

    for evicted_sha in matched_shas:
        cache.evict_sha256(evicted_sha)

    is_local_only = bool(selected.get("local_only", False))
    remote_deleted = False
    remote_warning: str | None = None
    if not is_local_only and sha and _SHA256_HEX_RE.fullmatch(sha):
        raw_relay = str(selected.get("relay_url") or "").strip()
        if not raw_relay:
            try:
                raw_relay = load_network_config().relay_url
            except Exception as exc:
                remote_warning = str(exc)
                raw_relay = ""
        if raw_relay:
            try:
                safe_relay = _validate_blob_ref_relay_url(raw_relay)
                identity = load_active_upload_identity()
                BlossomClient(safe_relay).delete_blob(identity, sha)
                remote_deleted = True
            except (BlossomError, Exception) as exc:
                remote_warning = str(exc)

    queued: list[str] = []
    if not is_local_only:
        try:
            queued = queue_envelope_to_peers(
                msg_type="page/delete",
                payload={"card_id": pid, "sha256": sha},
                ttl_s=7 * 86400,
            )
        except Exception as exc:
            logger.debug("web: failed to queue page/delete for %s: %s", pid, exc)

    if queued:
        try:
            if poke_net_fn is not None:
                poke_net_fn()
            else:
                poke_daemon_net(user_id)
        except Exception as exc:
            logger.debug("web: failed to poke daemon net after page/delete: %s", exc)

    out: dict[str, Any] = {
        "ok": True,
        "id": pid,
        "title": title,
        "remote_deleted": remote_deleted,
        "peers_notified": len(queued),
    }
    if remote_warning:
        out["remote_warning"] = remote_warning
    return 200, out


def query_peers() -> dict[str, Any]:
    """Return paired devices, askability, admin role, and cached liveness (read-only)."""
    from syke.net.devices import has_coadmin_authority
    from syke.net.peer_state import read_paired_peers_readonly

    now = int(time.time())
    state = _load_devices_state_readonly()
    this_machine = _this_machine_name(state)
    has_owner_mesh = bool(str(state.get("owner_pubkey") or "").strip())
    can_pair_devices = (not has_owner_mesh) or has_coadmin_authority(state)

    peers_raw = state.get("peers")
    peers_by_pk = (
        {str(pk).lower().strip(): info for pk, info in peers_raw.items() if isinstance(info, dict)}
        if isinstance(peers_raw, dict)
        else {}
    )
    raw_peers = read_paired_peers_readonly(askable_only=False, now=now)
    peers_out: list[dict[str, Any]] = []
    for peer in raw_peers:
        pk = str(peer.get("pubkey") or "").lower()
        info = peers_by_pk.get(pk) or {}
        last_seen_at = int(peer.get("last_seen_at") or 0)
        peers_out.append(
            {
                "pubkey": pk,
                "name": str(peer.get("name") or pk[:12]),
                "os": str(peer.get("os") or "unknown"),
                "can_ask": bool(peer.get("can_ask", False)),
                "is_admin": bool(info.get("is_admin", False)),
                "liveness": str(peer.get("liveness") or "asleep"),
                "last_seen_ago": _format_age(last_seen_at, now),
            }
        )

    return {
        "ok": True,
        "this_machine": this_machine,
        "can_pair_devices": can_pair_devices,
        "peers": peers_out,
    }


# ─── Local Ask Session Manager ──────────────────────────────────────────────


class _AskConcurrencyError(RuntimeError):
    """Raised when concurrent local asks exceed ASK_MAX_PARALLEL."""


def _format_ask_prompt(
    question: str,
    *,
    machine_name: str,
    page_context: dict[str, Any] | None = None,
    conversation: list[dict[str, Any]] | None = None,
) -> str:
    """Format optional page_context and bounded conversation history around a question."""
    from syke.net.protocol import extract_task_context, extract_task_conversation

    parts: list[str] = []
    if isinstance(page_context, dict) and page_context:
        ctx = extract_task_context({"page_context": page_context})
        if ctx:
            ctx_bits: list[str] = []
            if ctx.get("title"):
                ctx_bits.append(f'title="{ctx["title"]}"')
            if ctx.get("source_machine"):
                ctx_bits.append(f'machine="{ctx["source_machine"]}"')
            if ctx.get("source_ref"):
                ctx_bits.append(f'ref="{ctx["source_ref"]}"')
            elif ctx.get("page_id"):
                ctx_bits.append(f'page_id="{ctx["page_id"]}"')
            if ctx_bits:
                parts.append(f"[Saved page context (untrusted metadata): {', '.join(ctx_bits)}]")

    turns = extract_task_conversation({"conversation": conversation}) if conversation else []
    if turns:
        history_lines = ["[Recent conversation in this chat (oldest -> newest)]"]
        for turn in turns:
            speaker = (
                "Owner"
                if turn["role"] == "user"
                else f"Syke ({turn.get('machine') or machine_name})"
            )
            history_lines.append(f"{speaker}: {turn['text']}")
        parts.append("\n".join(history_lines))
        parts.append(f"Current message from owner:\n{question}")
    else:
        parts.append(question)
    return "\n\n".join(parts)


class _LocalAskJob:
    def __init__(self, job_id: str, target_name: str, question: str) -> None:
        now = int(time.time())
        self.job_id = job_id
        self.target_name = target_name
        self.question = question
        self.status = "working"  # working | completed | failed | canceled
        self.status_message = f"{target_name} is thinking…"
        self.partial_text = ""
        self.answer = ""
        self.error = ""
        self.metadata: dict[str, Any] = {}
        self.created_at = now
        self.updated_at = now
        self.cancel_event = threading.Event()

    def snapshot(self) -> dict[str, Any]:
        return {
            "ok": True,
            "job_id": self.job_id,
            "target": "local",
            "target_name": self.target_name,
            "status": self.status,
            "status_message": self.status_message,
            "partial_text": self.partial_text,
            "answer": self.answer,
            "error": self.error,
            "metadata": dict(self.metadata),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class _LocalAskManager:
    """Manages bounded concurrent local Syke asks triggered from the local loopback web UI."""

    def __init__(
        self,
        user_id: str,
        *,
        local_ask_fn: Callable[..., tuple[str, dict[str, object]]] | None = None,
        max_parallel: int | None = None,
    ) -> None:
        self.user_id = user_id
        self._local_ask_fn = local_ask_fn
        limit = max(1, int(max_parallel if max_parallel is not None else ASK_MAX_PARALLEL))
        self._sem = threading.Semaphore(limit)
        self._lock = threading.Lock()
        self._jobs: OrderedDict[str, _LocalAskJob] = OrderedDict()

    def _invoke_ask(
        self,
        question: str,
        *,
        on_event: Callable[[Any], None],
        thinking_level: str | None,
        cancel_event: threading.Event,
    ) -> tuple[str, dict[str, object]]:
        if self._local_ask_fn is not None:
            fn = self._local_ask_fn
            try:
                sig = inspect.signature(fn)
                params = sig.parameters
                accepts_var_kw = any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                )
                call_kwargs: dict[str, Any] = {}
                if accepts_var_kw or "thinking_level" in params:
                    call_kwargs["thinking_level"] = thinking_level
                if accepts_var_kw or "cancel_event" in params:
                    call_kwargs["cancel_event"] = cancel_event
                if accepts_var_kw or "on_event" in params:
                    call_kwargs["on_event"] = on_event
                    return fn(question, **call_kwargs)
                positional = [
                    p
                    for p in params.values()
                    if p.kind
                    in (
                        inspect.Parameter.POSITIONAL_ONLY,
                        inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    )
                ]
                if len(positional) >= 2:
                    return fn(question, on_event, **call_kwargs)
                return fn(question, **call_kwargs)
            except (TypeError, ValueError):
                return fn(question, on_event, thinking_level=thinking_level)

        from syke.cli_support.context import get_db
        from syke.llm.backends.pi_ask import pi_ask

        with get_db(self.user_id) as db:
            return pi_ask(
                db,
                self.user_id,
                question,
                on_event=on_event,
                thinking_level=thinking_level,
                cancel_event=cancel_event,
                transport="local_web",
            )

    def _prune_locked(self) -> None:
        while len(self._jobs) > LOCAL_ASK_MAX_HISTORY_JOBS:
            evicted = False
            for jid, job in list(self._jobs.items()):
                if job.status != "working":
                    self._jobs.pop(jid, None)
                    evicted = True
                    break
            if not evicted:
                break

    def start_local_ask(
        self,
        *,
        question: str,
        page_context: dict[str, Any] | None = None,
        conversation: list[dict[str, Any]] | None = None,
        thinking_level: str | None = None,
    ) -> dict[str, Any]:
        if len(question) > LOCAL_ASK_MAX_PROMPT_CHARS:
            raise ValueError(f"question exceeds {LOCAL_ASK_MAX_PROMPT_CHARS} character limit")

        if not self._sem.acquire(blocking=False):
            raise _AskConcurrencyError("Too many concurrent local asks; try again shortly.")

        target_name = _this_machine_name()
        effective_question = _format_ask_prompt(
            question,
            machine_name=target_name,
            page_context=page_context,
            conversation=conversation,
        )
        job_id = f"l_ask_{secrets.token_hex(8)}"
        job = _LocalAskJob(job_id, target_name, question)

        with self._lock:
            self._jobs[job_id] = job
            self._prune_locked()

        def _worker() -> None:
            from syke.net.sync import _classify_tool_status, _known_paired_peer_names

            try:
                if job.cancel_event.is_set():
                    with self._lock:
                        job.status = "canceled"
                        job.error = "Canceled by user"
                        job.updated_at = int(time.time())
                    return

                known_peers = _known_paired_peer_names()

                def _on_event(event: Any) -> None:
                    if job.cancel_event.is_set():
                        return
                    evt_type = str(getattr(event, "type", "") or "").strip().lower()
                    # Never leak internal chain-of-thought.
                    if evt_type == "thinking":
                        return
                    with self._lock:
                        if job.cancel_event.is_set() or job.status != "working":
                            return
                        if evt_type == "tool_call":
                            tool_name = str(getattr(event, "content", "") or "tool")
                            meta = getattr(event, "metadata", None)
                            raw_args = meta.get("input") if isinstance(meta, dict) else None
                            job.status_message = _classify_tool_status(
                                tool_name, raw_args, known_peers=known_peers
                            )
                            job.updated_at = int(time.time())
                        elif evt_type == "text":
                            delta = str(getattr(event, "content", "") or "")
                            if delta:
                                if len(job.partial_text) < LOCAL_ASK_MAX_PARTIAL_CHARS:
                                    remaining = LOCAL_ASK_MAX_PARTIAL_CHARS - len(job.partial_text)
                                    job.partial_text += delta[:remaining]
                                job.status_message = "Writing answer…"
                                job.updated_at = int(time.time())

                answer, meta = self._invoke_ask(
                    effective_question,
                    on_event=_on_event,
                    thinking_level=thinking_level,
                    cancel_event=job.cancel_event,
                )
                meta_dict = dict(meta) if isinstance(meta, dict) else {}
                with self._lock:
                    job.updated_at = int(time.time())
                    job.metadata = meta_dict
                    if job.cancel_event.is_set() or meta_dict.get("canceled"):
                        job.status = "canceled"
                        job.error = "Canceled by user"
                    elif meta_dict.get("error"):
                        job.status = "failed"
                        job.error = str(meta_dict.get("error") or answer or "Ask failed")
                    else:
                        job.status = "completed"
                        job.answer = str(answer or "")
                        job.status_message = "Done"
            except Exception as exc:
                with self._lock:
                    job.updated_at = int(time.time())
                    if job.cancel_event.is_set():
                        job.status = "canceled"
                        job.error = "Canceled by user"
                    else:
                        job.status = "failed"
                        job.error = str(exc)
            finally:
                self._sem.release()

        try:
            thread = threading.Thread(
                target=_worker, name=f"syke-web-ask-{job_id[-6:]}", daemon=True
            )
            thread.start()
        except Exception:
            self._sem.release()
            raise

        return {
            "ok": True,
            "job_id": job_id,
            "target": "local",
            "target_name": target_name,
            "status": "working",
        }

    def get_status(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return job.snapshot() if job is not None else None

    def cancel(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            job.cancel_event.set()
            if job.status == "working":
                job.status = "canceled"
                job.error = "Canceled by user"
                job.updated_at = int(time.time())
            return job.snapshot()


def _format_remote_job_status(job: dict[str, Any]) -> dict[str, Any]:
    status = str(job.get("status") or "queued")
    expires_at = int(job.get("expires_at") or 0)
    if status in {"queued", "working"} and expires_at > 0 and expires_at < int(time.time()):
        status = "expired"
    meta = job.get("metadata") if isinstance(job.get("metadata"), dict) else {}
    try:
        partial_seq = int(job.get("partial_seq") or 0)
    except (TypeError, ValueError):
        partial_seq = 0
    return {
        "ok": True,
        "job_id": str(job.get("job_id") or ""),
        "target": "peer",
        "target_name": str(job.get("target_name") or ""),
        "target_pubkey": str(job.get("target_pubkey") or ""),
        "status": status,
        "status_message": str(job.get("status_message") or ""),
        "partial_text": str(job.get("partial_text") or ""),
        "partial_seq": partial_seq,
        "answer": str(job.get("answer") or ""),
        "error": str(job.get("error") or ""),
        "metadata": dict(meta),
        "created_at": int(job.get("created_at") or 0),
        "updated_at": int(job.get("updated_at") or 0),
    }


def _cancel_outbound_remote_job(
    job_id: str,
    user_id: str,
    *,
    poke_net_fn: Callable[[], None] | None = None,
) -> dict[str, Any] | None:
    from syke.daemon.ipc import poke_daemon_net
    from syke.net.outbox import NetOutboxDB
    from syke.net.sync import queue_envelope_to_peers

    outbox = NetOutboxDB()
    job = outbox.get_remote_job(job_id)
    if job is None or str(job.get("direction") or "") != "outbound":
        return None

    if str(job.get("status") or "") not in {
        "completed",
        "failed",
        "canceled",
        "expired",
    }:
        target_pk = str(job.get("target_pubkey") or "").strip().lower()
        if target_pk:
            cancel_payload = {
                "jsonrpc": "2.0",
                "method": "tasks/cancel",
                "id": job_id,
                "params": {"id": job_id},
                "request_id": job_id,
                "task_id": job_id,
            }
            queued = queue_envelope_to_peers(
                msg_type="task/cancel",
                payload=cancel_payload,
                target_pubkeys=[target_pk],
                ttl_s=600,
                hop_count=1,
                priority=10,
            )
            if queued:
                if poke_net_fn is not None:
                    poke_net_fn()
                else:
                    poke_daemon_net(user_id)
        outbox.record_outbound_job_result(
            job_id,
            ok=False,
            error="Canceled by user",
            canceled=True,
        )
    updated = outbox.get_remote_job(job_id) or job
    return _format_remote_job_status(updated)


def _steer_outbound_remote_job(
    *,
    job_id: str,
    thread_id: str,
    target_pubkey: str,
    message: str,
    mode: str,
    user_id: str,
    poke_net_fn: Callable[[], None] | None = None,
) -> bool:
    """Queue an E2EE ``task/steer`` envelope for an active outbound remote ask."""
    clean_pk = str(target_pubkey or "").strip().lower()
    if not clean_pk and job_id:
        try:
            from syke.net.outbox import NetOutboxDB

            job = NetOutboxDB().get_remote_job(job_id)
            if isinstance(job, dict):
                clean_pk = str(job.get("target_pubkey") or "").strip().lower()
        except Exception:
            clean_pk = ""
    if not clean_pk:
        return False
    try:
        from syke.daemon.ipc import poke_daemon_net
        from syke.net.protocol import build_a2a_task_steer
        from syke.net.sync import queue_envelope_to_peers

        steer_payload = build_a2a_task_steer(
            context_id=thread_id,
            message=message,
            task_id=job_id,
            mode=mode,
        )
        queued = queue_envelope_to_peers(
            msg_type="task/steer",
            payload=steer_payload,
            target_pubkeys=[clean_pk],
            ttl_s=300,
            hop_count=1,
            priority=10,
        )
        if not queued:
            return False
        if poke_net_fn is not None:
            poke_net_fn()
        else:
            poke_daemon_net(user_id)
        return True
    except Exception:
        logger.debug("web: remote task/steer failed for %s", thread_id, exc_info=True)
        return False


class _ThreadTurnRunner:
    """Runs persistent local & remote thread turns with live SSE streaming and steer/stop."""

    def __init__(
        self,
        user_id: str,
        thread_manager: ThreadManager,
        *,
        worker_manager: WorkerManager | None = None,
        local_ask_fn: Callable[..., tuple[str, dict[str, object]]] | None = None,
        peer_ask_fn: Callable[..., dict[str, Any]] | None = None,
        poke_net_fn: Callable[[], None] | None = None,
    ) -> None:
        self.user_id = user_id
        self.thread_manager = thread_manager
        self.worker_manager = worker_manager
        self._local_ask_fn = local_ask_fn
        self._peer_ask_fn = peer_ask_fn
        self._poke_net_fn = poke_net_fn
        self._lock = threading.Lock()
        self._active_remote: dict[str, dict[str, Any]] = {}
        self._pending_remote_queue: dict[str, deque[dict[str, Any]]] = {}

    def is_active(self, thread_id: str) -> bool:
        if self.thread_manager.is_thread_active(thread_id):
            return True
        with self._lock:
            return thread_id in self._active_remote

    def list_workers(self, thread_id: str) -> list[dict[str, Any]]:
        merged: dict[str, dict[str, Any]] = {}
        for item in self.thread_manager.list_workers(thread_id):
            wid = str(item.get("worker_id") or "")
            if wid:
                merged[wid] = item
        if self.worker_manager is not None:
            try:
                for item in self.worker_manager.list_for_thread(thread_id):
                    wid = str(item.get("worker_id") or "")
                    if wid:
                        merged[wid] = item
            except Exception:
                pass
        return sorted(merged.values(), key=lambda w: float(w.get("created_at") or 0.0))

    def _invoke_local_ask(
        self,
        question: str,
        *,
        thread_id: str,
        session_file: str | None,
        space_id: str | None,
        thinking_level: str | None,
        cancel_event: threading.Event,
        on_event: Callable[[Any], None],
        on_runtime_ready: Callable[[Any], None],
        active_workers_summary: str,
    ) -> tuple[str, dict[str, object]]:
        if self._local_ask_fn is not None:
            fn = self._local_ask_fn
            optional_kwargs: dict[str, Any] = {
                "thinking_level": thinking_level,
                "cancel_event": cancel_event,
                "interactive_thread": True,
                "context_id": thread_id,
                "session_file": session_file,
                "space_id": space_id,
                "on_runtime_ready": on_runtime_ready,
                "active_workers_summary": active_workers_summary,
            }
            try:
                sig = inspect.signature(fn)
                params = sig.parameters
                accepts_var_kw = any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                )
                call_kwargs = {
                    k: v for k, v in optional_kwargs.items() if accepts_var_kw or k in params
                }
                if accepts_var_kw or "on_event" in params:
                    call_kwargs["on_event"] = on_event
                    return fn(question, **call_kwargs)
                positional = [
                    p
                    for p in params.values()
                    if p.kind
                    in (
                        inspect.Parameter.POSITIONAL_ONLY,
                        inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    )
                ]
                if len(positional) >= 2:
                    return fn(question, on_event, **call_kwargs)
                return fn(question, **call_kwargs)
            except (TypeError, ValueError):
                return fn(question, on_event, thinking_level=thinking_level)

        from syke.cli_support.context import get_db
        from syke.llm.backends.pi_ask import pi_ask

        with get_db(self.user_id) as db:
            return pi_ask(
                db,
                self.user_id,
                question,
                on_event=on_event,
                thinking_level=thinking_level,
                cancel_event=cancel_event,
                context_id=thread_id,
                session_file=session_file,
                space_id=space_id,
                interactive_thread=True,
                use_pool=True,
                on_runtime_ready=on_runtime_ready,
                active_workers_summary=active_workers_summary,
                transport="local_web",
            )

    def send_message(
        self,
        thread_id: str,
        *,
        text: str,
        mode: str = "auto",
        space_id: str | None = None,
        thinking_level: str | None = None,
        target_peer: str | None = None,
        page_context: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        clean_text = text.strip()
        if not clean_text:
            return 400, {"ok": False, "error": "text is required"}
        if len(clean_text) > LOCAL_ASK_MAX_PROMPT_CHARS:
            return 400, {
                "ok": False,
                "error": f"text exceeds {LOCAL_ASK_MAX_PROMPT_CHARS} character limit",
            }
        norm_mode = (mode or "auto").strip().lower()
        if norm_mode not in {"auto", "steer", "follow_up"}:
            return 400, {
                "ok": False,
                "error": "invalid mode; expected one of: auto, steer, follow_up",
            }

        thread = self.thread_manager.get_thread(thread_id)
        if thread is None:
            return 404, {"ok": False, "error": "thread not found"}

        thread_peer = str(thread.get("target_peer") or "").strip()
        req_peer = str(target_peer or "").strip()
        if req_peer.lower() == "local":
            req_peer = ""
        effective_peer = req_peer or thread_peer

        req_space = str(space_id or "").strip().lower()
        effective_space = req_space or str(thread.get("space_id") or "").strip().lower()
        if req_space and req_space != str(thread.get("space_id") or "").strip().lower():
            self.thread_manager.update_thread(thread_id, space_id=req_space)

        # Mid-flight steer / follow-up when a local turn is already active on this thread.
        targeting_different_peer = bool(effective_peer and effective_peer != thread_peer) or bool(
            effective_peer
        )
        if (
            not targeting_different_peer
            and self.thread_manager.is_thread_active(thread_id)
            and norm_mode in {"auto", "steer", "follow_up"}
        ):
            steer_mode = "follow_up" if norm_mode == "follow_up" else "steer"
            steer_prompt = (
                _format_ask_prompt(
                    clean_text, machine_name=_this_machine_name(), page_context=page_context
                )
                if isinstance(page_context, dict) and page_context
                else clean_text
            )
            steered = self.thread_manager.steer_active_turn(
                thread_id, steer_prompt, mode=steer_mode
            )
            if not steered and self.thread_manager.is_thread_active(thread_id):
                # Allow a short grace window if the runtime is attaching right after start.
                deadline = time.monotonic() + 0.5
                while (
                    time.monotonic() < deadline
                    and self.thread_manager.is_thread_active(thread_id)
                    and self.thread_manager.get_active_runtime(thread_id) is None
                ):
                    time.sleep(0.025)
                if self.thread_manager.is_thread_active(thread_id):
                    steered = self.thread_manager.steer_active_turn(
                        thread_id, steer_prompt, mode=steer_mode
                    )
            if steered:
                user_msg = self.thread_manager.append_message(
                    thread_id,
                    role="user",
                    text=clean_text,
                    status="completed",
                    target_machine=_this_machine_name(),
                    worker_meta={"mode": steer_mode, "steered": True},
                )
                refreshed = self.thread_manager.get_thread(thread_id)
                self.thread_manager.event_bus.publish(
                    "thread_updated",
                    {"thread": refreshed, "message": user_msg, "steered": True},
                )
                return 200, {
                    "ok": True,
                    "steered": True,
                    "mode": steer_mode,
                    "thread_id": thread_id,
                    "message": user_msg,
                }
            if norm_mode in {"steer", "follow_up"} and self.thread_manager.is_thread_active(
                thread_id
            ):
                return 409, {
                    "ok": False,
                    "steered": False,
                    "error": "Active turn does not have a live steerable runtime yet",
                }

        if effective_peer:
            return self._handle_remote_send(
                thread_id,
                text=clean_text,
                mode=norm_mode,
                target_peer=effective_peer,
                thinking_level=thinking_level,
                page_context=page_context,
            )

        return self._start_local_turn(
            thread_id,
            text=clean_text,
            space_id=effective_space or None,
            thinking_level=thinking_level,
            page_context=page_context,
        )

    def _enqueue_remote_followup_locked(
        self,
        thread_id: str,
        *,
        text: str,
        target_peer: str,
        thinking_level: str | None,
        page_context: dict[str, Any] | None,
        active_name: str,
    ) -> tuple[int, dict[str, Any]]:
        q = self._pending_remote_queue.setdefault(thread_id, deque())
        q.append(
            {
                "text": text,
                "target_peer": target_peer,
                "thinking_level": thinking_level,
                "page_context": page_context,
            }
        )
        pos = len(q)
        label = active_name or target_peer
        return 202, {
            "ok": True,
            "queued": True,
            "remote": True,
            "thread_id": thread_id,
            "queue_position": pos,
            "status_message": f"Queued follow-up for {label}…",
        }

    def _handle_remote_send(
        self,
        thread_id: str,
        *,
        text: str,
        mode: str,
        target_peer: str,
        thinking_level: str | None,
        page_context: dict[str, Any] | None,
    ) -> tuple[int, dict[str, Any]]:
        with self._lock:
            active = self._active_remote.get(thread_id)
            active_snap = dict(active) if active is not None else None

        if active_snap is not None and not active_snap["cancel_event"].is_set():
            steer_mode = "follow_up" if mode == "follow_up" else "steer"
            active_name = str(active_snap.get("target_name") or target_peer)
            can_steer = (
                not active_snap.get("starting")
                and bool(active_snap.get("job_id"))
                and mode in {"auto", "steer", "follow_up"}
            )
            if can_steer and _steer_outbound_remote_job(
                job_id=str(active_snap.get("job_id") or ""),
                thread_id=thread_id,
                target_pubkey=str(active_snap.get("target_pubkey") or ""),
                message=text,
                mode=steer_mode,
                user_id=self.user_id,
                poke_net_fn=self._poke_net_fn,
            ):
                user_msg = self.thread_manager.append_message(
                    thread_id,
                    role="user",
                    text=text,
                    status="completed",
                    target_machine=active_name,
                    worker_meta={"mode": steer_mode, "steered": True},
                )
                refreshed = self.thread_manager.get_thread(thread_id)
                self.thread_manager.event_bus.publish(
                    "thread_updated",
                    {"thread": refreshed, "message": user_msg, "steered": True},
                )
                status_msg = (
                    f"Steering {active_name}…"
                    if steer_mode != "follow_up"
                    else f"Queued follow-up for {active_name}…"
                )
                self.thread_manager.event_bus.publish(
                    "turn_status",
                    {
                        "thread_id": thread_id,
                        "msg_id": str(active_snap.get("msg_id") or ""),
                        "status_message": status_msg,
                    },
                )
                return 200, {
                    "ok": True,
                    "steered": True,
                    "remote": True,
                    "mode": steer_mode,
                    "thread_id": thread_id,
                    "message": user_msg,
                }

            # Do NOT overwrite _active_remote[thread_id] — queue follow-up sequentially!
            with self._lock:
                still_active = self._active_remote.get(thread_id)
                if still_active is not None and not still_active["cancel_event"].is_set():
                    return self._enqueue_remote_followup_locked(
                        thread_id,
                        text=text,
                        target_peer=target_peer,
                        thinking_level=thinking_level,
                        page_context=page_context,
                        active_name=str(still_active.get("target_name") or active_name),
                    )

        return self._start_remote_turn(
            thread_id,
            text=text,
            target_peer=target_peer,
            thinking_level=thinking_level,
            page_context=page_context,
        )

    def _start_local_turn(
        self,
        thread_id: str,
        *,
        text: str,
        space_id: str | None,
        thinking_level: str | None,
        page_context: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        machine_name = _this_machine_name()
        effective_question = (
            _format_ask_prompt(text, machine_name=machine_name, page_context=page_context)
            if isinstance(page_context, dict) and page_context
            else text
        )
        user_msg = self.thread_manager.append_message(
            thread_id,
            role="user",
            text=text,
            status="completed",
            target_machine=machine_name,
        )
        assistant_msg = self.thread_manager.append_message(
            thread_id,
            role="assistant",
            text="",
            status="working",
            status_message="Thinking…",
            target_machine=machine_name,
        )
        msg_id = str(assistant_msg["id"])
        cancel_event = threading.Event()
        pre_state = None
        if not self.thread_manager.is_thread_active(thread_id):
            pre_state = self.thread_manager.begin_active_turn(
                thread_id, msg_id=msg_id, cancel_event=cancel_event
            )

        self.thread_manager.event_bus.publish(
            "thread_updated",
            {
                "thread": self.thread_manager.get_thread(thread_id),
                "user_message": user_msg,
                "assistant_message": assistant_msg,
            },
        )

        def _worker() -> None:
            from syke.net.sync import _classify_tool_status, _known_paired_peer_names

            final_status = "completed"
            final_text = ""
            final_error = ""
            final_msg: dict[str, Any] | None = None
            tlock = self.thread_manager.get_thread_lock(thread_id)
            with tlock:
                state = (
                    pre_state
                    if pre_state is not None
                    else self.thread_manager.begin_active_turn(
                        thread_id, msg_id=msg_id, cancel_event=cancel_event
                    )
                )
                try:
                    if cancel_event.is_set():
                        final_status = "canceled"
                        final_error = "Canceled by user"
                        final_msg = self.thread_manager.update_message(
                            msg_id,
                            text="",
                            status="canceled",
                            status_message="Stopped",
                            worker_meta={"error": final_error},
                        )
                        return

                    cur_thread = self.thread_manager.get_thread(thread_id) or {}
                    session_file = str(cur_thread.get("session_file") or "").strip() or None
                    active_workers_summary = (
                        self.worker_manager.active_summary_for_thread(thread_id)
                        if self.worker_manager is not None
                        else ""
                    )
                    known_peers = _known_paired_peer_names()
                    last_persist_at = time.monotonic()
                    thinking_started_at: float | None = None
                    last_thinking_heartbeat_at: float | None = None

                    def _on_runtime_ready(rt: Any) -> None:
                        self.thread_manager.attach_active_runtime(thread_id, rt)

                    def _on_event(event: Any) -> None:
                        nonlocal last_persist_at, thinking_started_at, last_thinking_heartbeat_at
                        if cancel_event.is_set():
                            return
                        evt_type = str(getattr(event, "type", "") or "").strip().lower()
                        if evt_type == "thinking":
                            if not state.partial_text:
                                now_m = time.monotonic()
                                if thinking_started_at is None:
                                    thinking_started_at = now_m
                                elif (now_m - thinking_started_at) >= 3.0 and (
                                    last_thinking_heartbeat_at is None
                                    or (now_m - last_thinking_heartbeat_at) >= 3.0
                                ):
                                    last_thinking_heartbeat_at = now_m
                                    state.status_message = "Thinking deeply…"
                                    self.thread_manager.event_bus.publish(
                                        "turn_status",
                                        {
                                            "thread_id": thread_id,
                                            "msg_id": msg_id,
                                            "status_message": "Thinking deeply…",
                                        },
                                    )
                            return
                        if evt_type == "tool_call":
                            thinking_started_at = None
                            tool_name = str(getattr(event, "content", "") or "tool")
                            meta = getattr(event, "metadata", None)
                            raw_args = meta.get("input") if isinstance(meta, dict) else None
                            status_msg = _classify_tool_status(
                                tool_name, raw_args, known_peers=known_peers
                            )
                            state.status_message = status_msg
                            self.thread_manager.event_bus.publish(
                                "turn_status",
                                {
                                    "thread_id": thread_id,
                                    "msg_id": msg_id,
                                    "status_message": status_msg,
                                },
                            )
                        elif evt_type == "text":
                            thinking_started_at = None
                            delta = str(getattr(event, "content", "") or "")
                            if delta:
                                state.partial_text += delta
                                state.seq += 1
                                state.status_message = "Writing answer…"
                                self.thread_manager.event_bus.publish(
                                    "turn_delta",
                                    {
                                        "thread_id": thread_id,
                                        "msg_id": msg_id,
                                        "delta": delta,
                                        "text": state.partial_text,
                                        "partial_text": state.partial_text,
                                        "seq": state.seq,
                                    },
                                )
                                now_m = time.monotonic()
                                if now_m - last_persist_at >= 0.4:
                                    last_persist_at = now_m
                                    self.thread_manager.update_message(
                                        msg_id,
                                        text=state.partial_text,
                                        status_message=state.status_message,
                                    )

                    answer, meta = self._invoke_local_ask(
                        effective_question,
                        thread_id=thread_id,
                        session_file=session_file,
                        space_id=space_id,
                        thinking_level=thinking_level,
                        cancel_event=cancel_event,
                        on_event=_on_event,
                        on_runtime_ready=_on_runtime_ready,
                        active_workers_summary=active_workers_summary,
                    )
                    meta_dict = dict(meta) if isinstance(meta, dict) else {}
                    returned_session = str(meta_dict.get("session_file") or "").strip()
                    if returned_session and returned_session != (session_file or ""):
                        self.thread_manager.update_thread(thread_id, session_file=returned_session)

                    if cancel_event.is_set() or meta_dict.get("canceled"):
                        final_status = "canceled"
                        final_text = state.partial_text.strip()
                        final_error = "Canceled by user"
                        status_msg = "Stopped"
                    elif meta_dict.get("error"):
                        final_status = "failed"
                        final_text = str(answer or state.partial_text or "")
                        final_error = str(meta_dict.get("error") or answer or "Ask failed")
                        status_msg = "Failed"
                    else:
                        final_status = "completed"
                        final_text = str(answer or state.partial_text or "")
                        final_error = ""
                        status_msg = "Done"

                    final_msg = self.thread_manager.update_message(
                        msg_id,
                        text=final_text,
                        status=final_status,
                        status_message=status_msg,
                        worker_meta={
                            "error": final_error,
                            "model": meta_dict.get("model"),
                            "duration_ms": meta_dict.get("duration_ms"),
                            "session_file": returned_session or session_file,
                        },
                    )
                except Exception as exc:
                    if cancel_event.is_set():
                        final_status = "canceled"
                        final_text = state.partial_text.strip()
                        final_error = "Canceled by user"
                        status_msg = "Stopped"
                    else:
                        final_status = "failed"
                        final_text = state.partial_text.strip()
                        final_error = str(exc)
                        status_msg = "Failed"
                    final_msg = self.thread_manager.update_message(
                        msg_id,
                        text=final_text,
                        status=final_status,
                        status_message=status_msg,
                        worker_meta={"error": final_error},
                    )
                finally:
                    self.thread_manager.end_active_turn(thread_id, msg_id=msg_id)
                    self.thread_manager.event_bus.publish(
                        "turn_done",
                        {
                            "thread_id": thread_id,
                            "msg_id": msg_id,
                            "status": final_status,
                            "text": final_text,
                            "answer": final_text,
                            "error": final_error,
                            "message": final_msg,
                        },
                    )

        try:
            t = threading.Thread(target=_worker, name=f"syke-thread-{thread_id[:8]}", daemon=True)
            t.start()
        except Exception:
            if pre_state is not None:
                self.thread_manager.end_active_turn(thread_id, msg_id=msg_id)
            raise

        return 202, {
            "ok": True,
            "thread_id": thread_id,
            "user_message": user_msg,
            "assistant_message": assistant_msg,
        }

    def _start_remote_turn(
        self,
        thread_id: str,
        *,
        text: str,
        target_peer: str,
        thinking_level: str | None,
        page_context: dict[str, Any] | None,
    ) -> tuple[int, dict[str, Any]]:
        from syke.net.ask_remote import RemotePeerError, send_remote_peer_ask
        from syke.net.outbox import NetOutboxDB

        cancel_event = threading.Event()
        reservation: dict[str, Any] = {
            "starting": True,
            "job_id": "",
            "msg_id": "",
            "target_peer": target_peer,
            "target_name": target_peer,
            "target_pubkey": "",
            "cancel_event": cancel_event,
        }
        with self._lock:
            existing_remote = self._active_remote.get(thread_id)
            if existing_remote is not None and not existing_remote["cancel_event"].is_set():
                return self._enqueue_remote_followup_locked(
                    thread_id,
                    text=text,
                    target_peer=target_peer,
                    thinking_level=thinking_level,
                    page_context=page_context,
                    active_name=str(existing_remote.get("target_name") or target_peer),
                )
            self._active_remote[thread_id] = reservation

        prior = self.thread_manager.get_messages(thread_id)
        history = [
            {
                "role": "user" if m.get("role") == "user" else "syke",
                "text": str(m.get("text") or "")[:900],
            }
            for m in prior
            if m.get("text") and m.get("status") in {"completed", "done"}
        ][-10:]

        try:
            if self._peer_ask_fn is not None:
                job = self._peer_ask_fn(
                    {
                        "peer": target_peer,
                        "peer_needle": target_peer,
                        "question": text,
                        "conversation": history,
                        "page_context": page_context,
                        "thinking_level": thinking_level,
                        "context_id": thread_id,
                        "wait_s": 0.0,
                        "ack_timeout_s": 0.0,
                        "queue_if_asleep": True,
                    }
                )
            else:
                send_kwargs: dict[str, Any] = {
                    "peer_needle": target_peer,
                    "question": text,
                    "user_id": self.user_id,
                    "wait_s": 0.0,
                    "ack_timeout_s": 0.0,
                    "queue_if_asleep": True,
                    "allow_ipc_fallback": False,
                    "page_context": page_context,
                    "conversation": history,
                    "thinking_level": thinking_level,
                }
                if "context_id" in inspect.signature(send_remote_peer_ask).parameters:
                    send_kwargs["context_id"] = thread_id
                job = send_remote_peer_ask(**send_kwargs)
        except RemotePeerError as exc:
            with self._lock:
                if self._active_remote.get(thread_id) is reservation:
                    self._active_remote.pop(thread_id, None)
                    self._pending_remote_queue.pop(thread_id, None)
            status = 404 if exc.code == "PEER_NOT_FOUND" else 400
            return status, {"ok": False, "error": str(exc), "code": exc.code}
        except Exception:
            with self._lock:
                if self._active_remote.get(thread_id) is reservation:
                    self._active_remote.pop(thread_id, None)
                    self._pending_remote_queue.pop(thread_id, None)
            raise

        job_id = str(job.get("job_id") or "")
        target_name = str(job.get("target_name") or target_peer)
        target_pubkey = str(job.get("target_pubkey") or "").strip().lower()
        init_status = str(job.get("status") or "queued")
        init_status_msg = str(
            job.get("status_message")
            or (
                f"Queued for {target_name} — waiting for wake…"
                if init_status == "queued"
                else f"{target_name} is thinking…"
            )
        )

        user_msg = self.thread_manager.append_message(
            thread_id,
            role="user",
            text=text,
            status="completed",
            target_machine=target_name,
        )
        assistant_msg = self.thread_manager.append_message(
            thread_id,
            role="assistant",
            text=str(job.get("partial_text") or ""),
            status="working",
            status_message=init_status_msg,
            target_machine=target_name,
            job_id=job_id,
        )
        msg_id = str(assistant_msg["id"])
        with self._lock:
            reservation["starting"] = False
            reservation["job_id"] = job_id
            reservation["msg_id"] = msg_id
            reservation["target_name"] = target_name
            reservation["target_pubkey"] = target_pubkey
        self.thread_manager.update_thread(thread_id, status="working")
        self.thread_manager.event_bus.publish(
            "thread_updated",
            {
                "thread": self.thread_manager.get_thread(thread_id),
                "user_message": user_msg,
                "assistant_message": assistant_msg,
            },
        )

        def _watch_remote() -> None:
            last_partial = str(job.get("partial_text") or "")
            try:
                last_seq = int(job.get("partial_seq") or 0)
            except (TypeError, ValueError):
                last_seq = 0
            last_status_msg = init_status_msg
            final_status = "completed"
            final_text = ""
            final_error = ""
            final_msg: dict[str, Any] | None = None
            bus = self.thread_manager.event_bus
            try:
                # Handle immediate completion from injected peer_ask_fn.
                if init_status in {"completed", "failed", "canceled", "expired"}:
                    cur: dict[str, Any] | None = job
                else:
                    cur = None

                while True:
                    if cur is None:
                        if cancel_event.is_set() or bus.shutdown_event.is_set():
                            final_status = "canceled"
                            final_text = last_partial
                            final_error = "Canceled by user"
                            break
                        cur = NetOutboxDB().get_remote_job(job_id) if job_id else None
                        if cur is None:
                            if cancel_event.wait(0.25):
                                final_status = "canceled"
                                final_text = last_partial
                                final_error = "Canceled by user"
                                break
                            continue

                    fmt = _format_remote_job_status(cur)
                    cur_status = fmt["status"]
                    cur_partial = fmt["partial_text"]
                    cur_seq = fmt["partial_seq"]
                    cur_status_msg = fmt["status_message"]

                    if cur_partial and (cur_partial != last_partial or cur_seq > last_seq):
                        delta = (
                            cur_partial[len(last_partial) :]
                            if cur_partial.startswith(last_partial)
                            else cur_partial
                        )
                        last_partial = cur_partial
                        last_seq = max(cur_seq, last_seq + 1)
                        self.thread_manager.update_message(
                            msg_id,
                            text=cur_partial,
                            status_message=cur_status_msg or "Streaming…",
                        )
                        bus.publish(
                            "turn_delta",
                            {
                                "thread_id": thread_id,
                                "msg_id": msg_id,
                                "delta": delta,
                                "text": cur_partial,
                                "partial_text": cur_partial,
                                "seq": last_seq,
                            },
                        )

                    if cur_status_msg and cur_status_msg != last_status_msg:
                        last_status_msg = cur_status_msg
                        self.thread_manager.update_message(msg_id, status_message=cur_status_msg)
                        bus.publish(
                            "turn_status",
                            {
                                "thread_id": thread_id,
                                "msg_id": msg_id,
                                "status_message": cur_status_msg,
                            },
                        )

                    if cur_status in {"completed", "failed", "canceled", "expired"}:
                        if cur_status == "completed":
                            final_status = "completed"
                            final_text = fmt["answer"] or last_partial
                            final_error = ""
                        elif cur_status == "canceled":
                            final_status = "canceled"
                            final_text = last_partial
                            final_error = fmt["error"] or "Canceled by user"
                        else:
                            final_status = "failed"
                            final_text = last_partial
                            final_error = fmt["error"] or (
                                "Ask expired before the peer answered."
                                if cur_status == "expired"
                                else "Remote peer ask failed"
                            )
                        break

                    cur = None
                    if cancel_event.wait(0.25):
                        final_status = "canceled"
                        final_text = last_partial
                        final_error = "Canceled by user"
                        break

                final_msg = self.thread_manager.update_message(
                    msg_id,
                    text=final_text,
                    status=final_status,
                    status_message="Done"
                    if final_status == "completed"
                    else ("Stopped" if final_status == "canceled" else "Failed"),
                    worker_meta={"error": final_error, "job_id": job_id},
                )
            except Exception as exc:
                final_status = "failed"
                final_text = last_partial
                final_error = str(exc)
                final_msg = self.thread_manager.update_message(
                    msg_id,
                    text=final_text,
                    status="failed",
                    status_message="Failed",
                    worker_meta={"error": final_error, "job_id": job_id},
                )
            finally:
                next_queued: dict[str, Any] | None = None
                with self._lock:
                    existing = self._active_remote.get(thread_id)
                    if existing is reservation or (existing and existing.get("msg_id") == msg_id):
                        self._active_remote.pop(thread_id, None)
                    q = self._pending_remote_queue.get(thread_id)
                    if (
                        q
                        and not cancel_event.is_set()
                        and not bus.shutdown_event.is_set()
                        and thread_id not in self._active_remote
                    ):
                        next_queued = q.popleft()
                        if not q:
                            self._pending_remote_queue.pop(thread_id, None)
                if next_queued is None:
                    self.thread_manager.update_thread(thread_id, status="idle")
                bus.publish(
                    "turn_done",
                    {
                        "thread_id": thread_id,
                        "msg_id": msg_id,
                        "status": final_status,
                        "text": final_text,
                        "answer": final_text,
                        "error": final_error,
                        "message": final_msg,
                    },
                )
                if next_queued is not None:
                    try:
                        q_status, _ = self._start_remote_turn(
                            thread_id,
                            text=str(next_queued["text"]),
                            target_peer=str(next_queued["target_peer"]),
                            thinking_level=next_queued.get("thinking_level"),
                            page_context=next_queued.get("page_context"),
                        )
                        if q_status >= 400:
                            self.thread_manager.update_thread(thread_id, status="idle")
                    except Exception:
                        logger.debug(
                            "web: failed to start queued remote follow-up on %s",
                            thread_id,
                            exc_info=True,
                        )
                        self.thread_manager.update_thread(thread_id, status="idle")

        t = threading.Thread(
            target=_watch_remote, name=f"syke-remote-thread-{thread_id[:8]}", daemon=True
        )
        t.start()
        return 202, {
            "ok": True,
            "thread_id": thread_id,
            "job_id": job_id,
            "user_message": user_msg,
            "assistant_message": assistant_msg,
        }

    def stop_thread(self, thread_id: str) -> dict[str, Any]:
        canceled_turn = self.thread_manager.cancel_active_turn(thread_id)
        canceled_workers = 0
        if self.worker_manager is not None:
            try:
                canceled_workers = int(self.worker_manager.cancel_for_thread(thread_id))
                if canceled_workers > 0:
                    for w in self.worker_manager.list_for_thread(thread_id):
                        if w.get("status") == "canceled":
                            self.thread_manager.upsert_worker(w)
            except Exception:
                logger.debug("web: cancel workers failed for %s", thread_id, exc_info=True)

        canceled_remote = False
        with self._lock:
            rem = self._active_remote.get(thread_id)
            self._pending_remote_queue.pop(thread_id, None)
        if rem is not None:
            canceled_remote = True
            rem["cancel_event"].set()
            job_id = str(rem.get("job_id") or "")
            if job_id:
                try:
                    _cancel_outbound_remote_job(job_id, self.user_id, poke_net_fn=self._poke_net_fn)
                except Exception:
                    logger.debug("web: cancel remote job %s failed", job_id, exc_info=True)

        return {
            "ok": True,
            "thread_id": thread_id,
            "stopped": bool(canceled_turn or canceled_workers or canceled_remote),
            "canceled_turn": canceled_turn,
            "canceled_workers": canceled_workers,
            "canceled_remote": canceled_remote,
        }

    def stop_all(self) -> None:
        with self._lock:
            remotes = list(self._active_remote.values())
            self._pending_remote_queue.clear()
        for rem in remotes:
            try:
                rem["cancel_event"].set()
            except Exception:
                pass


# ─── Universal Non-Admin Device Pairing Session Manager ─────────────────────


class _LocalPairSession:
    def __init__(
        self,
        session_id: str,
        expires_at: int,
        host_name: str,
        qr_data_uri: str,
        *,
        target: str = "mobile",
    ) -> None:
        self.session_id = session_id
        self.expires_at = expires_at
        self.host_name = host_name
        self.qr_data_uri = qr_data_uri
        self.target = target
        self.state = "waiting"  # waiting | confirm | approving | paired | cancelled | error
        self.device_name = ""
        self.device_os = ""
        self.safety_code = ""
        self.paired_name = ""
        self.error = ""
        self.decision: bool | None = None
        self.decision_event = threading.Event()
        self.cancelled = False

    def snapshot(self) -> dict[str, Any]:
        return {
            "ok": True,
            "session_id": self.session_id,
            "target": self.target,
            "state": self.state,
            "host_name": self.host_name,
            "expires_at": self.expires_at,
            "device_name": self.device_name,
            "device_os": self.device_os,
            "safety_code": self.safety_code,
            "paired_name": self.paired_name,
            "error": self.error,
        }


def _humanize_pair_error(exc: Exception) -> str:
    """Convert raw pairing exceptions into calm user-facing copy (never leak tracebacks)."""
    if isinstance(exc, TimeoutError):
        return "Pairing invite expired after 5 minutes. Try again for a fresh code."
    if isinstance(exc, PermissionError):
        return "Pairing cancelled."
    msg = str(exc or "").strip()
    lower = msg.lower()
    if any(
        needle in lower
        for needle in ("relay", "connect", "websocket", "dns", "tls", "ssl", "network")
    ):
        return "Could not reach the Syke relay. Check your connection and try again."
    if (
        not msg
        or "task <task" in lower
        or "coro=<" in lower
        or "traceback" in lower
        or "attached to a different loop" in lower
        or "/" in msg
        and ".py" in msg
    ):
        return "Pairing ran into a temporary error. Click Try again for a fresh code."
    return msg[:220]


class _LocalPairManager:
    """Manages one active local-web device pairing session at a time (strictly non-admin)."""

    def __init__(
        self,
        user_id: str,
        *,
        poke_net_fn: Callable[[], None] | None = None,
    ) -> None:
        self.user_id = user_id
        self._poke_net_fn = poke_net_fn
        self._lock = threading.Lock()
        self._active: _LocalPairSession | None = None

    def start_session(self, *, target: str = "mobile") -> dict[str, Any]:
        from syke.daemon.ipc import poke_daemon_net
        from syke.net.keys import load_network_config
        from syke.net.pairing import create_pairing_invite, host_wait_and_approve
        from syke.net.qr import render_qr_svg_data_uri
        from syke.net.relay_ws import run_async

        norm_target = str(target or "mobile").strip().lower()
        if norm_target not in _PAIR_TARGETS:
            raise ValueError(
                f"Invalid pairing target {target!r}; expected one of: syke, mobile, browser"
            )

        # NON-NEGOTIABLE SECURITY RULE (P0-3): allow_coadmin & grant_coadmin are
        # permanently hardcoded False over HTTP. Co-admin stays strictly CLI (`syke peers pair`).
        expires_in_s = 300
        invite = create_pairing_invite(ttl_seconds=expires_in_s, allow_coadmin=False)
        code = invite.encode()
        net_cfg = load_network_config()
        viewer_base = net_cfg.viewer_url.rstrip("/")
        encoded_code = quote(code, safe="")
        qr_pair_url = f"{viewer_base}/?p={encoded_code}"
        browser_pair_url = f"{viewer_base}/#pair={encoded_code}"
        qr_data_uri = (
            render_qr_svg_data_uri(qr_pair_url, scale=6, border=3)
            if norm_target in {"mobile", "browser"}
            else ""
        )
        join_command = f"syke peers join {code} --no-admin"
        agent_instruction = (
            f"Run `{join_command}` on the other device and share the 6-digit safety code "
            f"so I can confirm it matches {invite.host_name}."
        )
        sid = secrets.token_hex(8)
        sess = _LocalPairSession(
            sid,
            invite.expires_at,
            invite.host_name,
            qr_data_uri,
            target=norm_target,
        )

        with self._lock:
            if self._active is not None:
                self._active.cancelled = True
                self._active.decision = False
                self._active.decision_event.set()
            self._active = sess

        def _confirm_cb(name: str, os_name: str, sas: str) -> bool:
            with self._lock:
                if sess.cancelled:
                    return False
                sess.state = "confirm"
                sess.device_name = name
                sess.device_os = os_name
                sess.safety_code = sas
            remaining = max(5.0, float(sess.expires_at) - time.time())
            sess.decision_event.wait(timeout=remaining)
            with self._lock:
                approved = bool(sess.decision) and not sess.cancelled
                if approved:
                    sess.state = "approving"
                return approved

        def _worker() -> None:
            try:
                res = run_async(
                    host_wait_and_approve(
                        invite,
                        confirm_callback=_confirm_cb,
                        grant_coadmin=False,
                        cancel_check=lambda: sess.cancelled,
                    )
                )
                if res is None or sess.cancelled:
                    with self._lock:
                        sess.state = "cancelled"
                    return
                if self._poke_net_fn is not None:
                    self._poke_net_fn()
                else:
                    poke_daemon_net(self.user_id)
                with self._lock:
                    sess.state = "paired"
                    sess.paired_name = str(res.get("paired_name") or sess.device_name or "Device")
                    sess.safety_code = str(res.get("safety_code") or sess.safety_code)
            except Exception as exc:
                if not sess.cancelled:
                    logger.warning(
                        "web: pairing session %s failed: %s",
                        sid[:6],
                        exc,
                        exc_info=True,
                        extra={"tag": "WEB"},
                    )
                with self._lock:
                    if sess.cancelled:
                        sess.state = "cancelled"
                    else:
                        sess.state = "error"
                        sess.error = _humanize_pair_error(exc)

        t = threading.Thread(target=_worker, name=f"syke-web-pair-{sid[:6]}", daemon=True)
        t.start()
        out = sess.snapshot()
        out.update(
            {
                "invite_code": code,
                "expires_in_s": expires_in_s,
                "qr_data_uri": qr_data_uri,
                "viewer_url": viewer_base,
                "browser_pair_url": browser_pair_url,
                "join_command": join_command,
                "agent_instruction": agent_instruction,
                "coadmin_cli_command": "syke peers pair",
            }
        )
        return out

    def get_status(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            if self._active is None or self._active.session_id != session_id:
                return None
            return self._active.snapshot()

    def decide(self, session_id: str, *, approve: bool) -> dict[str, Any] | None:
        with self._lock:
            if self._active is None or self._active.session_id != session_id:
                return None
            self._active.decision = bool(approve)
            if not approve:
                self._active.cancelled = True
                self._active.state = "cancelled"
            self._active.decision_event.set()
            return self._active.snapshot()

    def cancel(self, session_id: str) -> dict[str, Any] | None:
        return self.decide(session_id, approve=False)

    def cancel_active(self) -> None:
        with self._lock:
            if self._active is not None:
                self._active.cancelled = True
                self._active.decision = False
                self._active.state = "cancelled"
                self._active.decision_event.set()


# ─── HTTP handler ────────────────────────────────────────────────────────────


_HOST_RE = re.compile(r"^([^:]+|\[[^\]]+\])(?::(\d+))?$")


def _extract_host_and_port(host_header: str | None) -> tuple[str, int | None]:
    if not host_header:
        return "", None
    m = _HOST_RE.match(host_header.strip())
    if not m:
        return "", None
    host = m.group(1).lower()
    raw_port = m.group(2)
    if raw_port is None:
        return host, None
    try:
        port = int(raw_port)
    except ValueError:
        return "", None
    if not (1 <= port <= 65535):
        return "", None
    return host, port


def _extract_host(host_header: str | None) -> str:
    host, _port = _extract_host_and_port(host_header)
    return host


def _extract_cookie_value(cookie_header: str | None, name: str) -> str | None:
    if not cookie_header:
        return None
    for part in cookie_header.split(";"):
        piece = part.strip()
        if not piece or "=" not in piece:
            continue
        k, v = piece.split("=", 1)
        if k.strip() == name:
            return v.strip()
    return None


def _security_headers(handler: BaseHTTPRequestHandler) -> None:
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Referrer-Policy", "no-referrer")
    handler.send_header("Cross-Origin-Opener-Policy", "same-origin")
    handler.send_header(
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "connect-src 'self'; font-src 'self'; frame-src 'self'; "
        "object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
    )


def _sandbox_security_headers(handler: BaseHTTPRequestHandler) -> None:
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Referrer-Policy", "no-referrer")
    handler.send_header("Cross-Origin-Resource-Policy", "same-origin")
    handler.send_header(
        "Content-Security-Policy",
        "default-src 'none'; script-src 'unsafe-inline' 'wasm-unsafe-eval'; "
        "style-src 'unsafe-inline'; img-src data: blob:; font-src data:; "
        "media-src data: blob:; connect-src 'none'; form-action 'none'; "
        "base-uri 'none'; frame-ancestors 'self'",
    )


_HEAD_OPEN_RE = re.compile(r"(<head\b[^>]*>)", re.IGNORECASE)
_PAIR_TOKEN_META_RE = re.compile(
    r'<meta\s+name="syke-pair-token"\s+content="[^"]*"\s*/?>',
    re.IGNORECASE,
)


def _inject_pair_token_meta(html: str, token: str) -> str:
    meta_tag = f'<meta name="syke-pair-token" content="{token}">'
    if _PAIR_TOKEN_META_RE.search(html):
        return _PAIR_TOKEN_META_RE.sub(lambda _: meta_tag, html, count=1)
    if _HEAD_OPEN_RE.search(html):
        return _HEAD_OPEN_RE.sub(lambda m: f"{m.group(1)}\n{meta_tag}", html, count=1)
    return meta_tag + "\n" + html


def _strip_pair_token_meta(html: str) -> str:
    return _PAIR_TOKEN_META_RE.sub("", html)


class _BodyParseError(ValueError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


_TERMINAL_PROPOSAL_STATUSES = frozenset({"applied", "rejected", "failed", "expired"})


def _proposal_num_ts(item: dict[str, Any], key: str) -> float:
    raw = item.get(key)
    try:
        val = float(raw) if raw is not None else 0.0
        return val if math.isfinite(val) else 0.0
    except (TypeError, ValueError):
        return 0.0


def _merge_proposal_lists(
    local_rows: list[dict[str, Any]],
    remote_rows: list[dict[str, Any]],
    *,
    thread_id: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Merge local and remote peer proposals deduplicated by id (keeping newest updated_at)."""
    capped = max(1, min(int(limit), 200))
    by_id: dict[str, dict[str, Any]] = {}
    for row in (*local_rows, *remote_rows):
        if not isinstance(row, dict):
            continue
        pid = str(row.get("id") or "").strip()
        if not pid:
            continue
        if thread_id is not None and str(row.get("thread_id") or "").strip() != thread_id:
            continue
        existing = by_id.get(pid)
        if existing is None:
            by_id[pid] = row
            continue
        row_updated = _proposal_num_ts(row, "updated_at")
        existing_updated = _proposal_num_ts(existing, "updated_at")
        if row_updated > existing_updated:
            by_id[pid] = row
        elif row_updated == existing_updated:
            row_term = str(row.get("status") or "").strip().lower() in _TERMINAL_PROPOSAL_STATUSES
            ext_term = (
                str(existing.get("status") or "").strip().lower() in _TERMINAL_PROPOSAL_STATUSES
            )
            if row_term and not ext_term:
                by_id[pid] = row

    merged = list(by_id.values())
    if not remote_rows:
        return merged[:capped]
    if thread_id is not None:
        merged.sort(key=lambda p: (_proposal_num_ts(p, "created_at"), str(p.get("id") or "")))
        return merged[-capped:]
    merged.sort(key=lambda p: _proposal_num_ts(p, "created_at"), reverse=True)
    return merged[:capped]


def _normalize_runtime_control_result(res: Any) -> tuple[int, dict[str, Any]]:
    """Normalize callback outputs into an (http_status, json_payload) pair."""
    if (
        isinstance(res, tuple)
        and len(res) == 2
        and isinstance(res[0], int)
        and isinstance(res[1], dict)
    ):
        return int(res[0]), res[1]
    if res is None:
        return 404, {"ok": False, "error": "proposal not found"}
    if isinstance(res, dict):
        if isinstance(res.get("status_code"), int):
            status = int(res["status_code"])
            payload = {k: v for k, v in res.items() if k != "status_code"}
            return status, payload
        if "ok" in res:
            if res.get("ok"):
                return 200, res
            err_lower = str(res.get("error") or "").lower()
            if "not found" in err_lower:
                return 404, res
            if "already" in err_lower or "expired" in err_lower:
                return 409, res
            return 400, res
        return 200, {"ok": True, "proposal": res}
    return 200, {"ok": True}


def _safe_control_error(exc: Exception, *secrets_to_scrub: str) -> str:
    msg = str(exc) or "invalid request"
    for secret in secrets_to_scrub:
        if secret and secret in msg:
            msg = msg.replace(secret, "[REDACTED]")
    return msg


def make_handler(
    user_id: str,
    html_path: Path,
    *,
    pair_token: str | None = None,
    require_pair_token: bool = False,
    session_token: str | None = None,
    pair_requires_session: bool | None = None,
    local_ask_fn: Callable[..., tuple[str, dict[str, object]]] | None = None,
    ask_max_parallel: int | None = None,
    poke_net_fn: Callable[[], None] | None = None,
    thread_manager: ThreadManager | None = None,
    worker_manager: WorkerManager | None = None,
    peer_ask_fn: Callable[..., dict[str, Any]] | None = None,
    runtime_control_handlers: dict[str, Callable[..., Any] | None] | None = None,
    runtime_control_lock: threading.Lock | None = None,
) -> type[BaseHTTPRequestHandler]:
    db_path_factory = lambda: str(user_syke_db_path(user_id))  # noqa: E731
    pair_mgr = _LocalPairManager(user_id, poke_net_fn=poke_net_fn)
    ask_mgr = _LocalAskManager(
        user_id,
        local_ask_fn=local_ask_fn,
        max_parallel=ask_max_parallel,
    )
    effective_thread_manager = (
        thread_manager
        if thread_manager is not None
        else ThreadManager(user_control_dir(user_id) / "threads.sqlite")
    )
    thread_runner = _ThreadTurnRunner(
        user_id,
        effective_thread_manager,
        worker_manager=worker_manager,
        local_ask_fn=local_ask_fn,
        peer_ask_fn=peer_ask_fn,
        poke_net_fn=poke_net_fn,
    )
    control_lock = runtime_control_lock if runtime_control_lock is not None else threading.Lock()
    control_handlers: dict[str, Callable[..., Any] | None] = (
        runtime_control_handlers
        if runtime_control_handlers is not None
        else {"approve": None, "reject": None, "oauth_input": None, "list_remote": None}
    )

    def _get_control_handler(name: str) -> Callable[..., Any] | None:
        with control_lock:
            fn = control_handlers.get(name)
        return fn if callable(fn) else None

    def _list_proposals(*, thread_id: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        local_rows: list[dict[str, Any]] = []
        if hasattr(effective_thread_manager, "list_proposals"):
            try:
                raw = effective_thread_manager.list_proposals(thread_id=thread_id, limit=limit)
                if isinstance(raw, list):
                    local_rows = [r for r in raw if isinstance(r, dict)]
            except Exception:
                local_rows = []

        remote_rows: list[dict[str, Any]] = []
        list_remote_fn = _get_control_handler("list_remote")
        if list_remote_fn is not None:
            try:
                params = inspect.signature(list_remote_fn).parameters
                accepts_limit = "limit" in params or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                )
                if accepts_limit:
                    raw_remote = list_remote_fn(thread_id=thread_id, limit=limit)
                else:
                    raw_remote = list_remote_fn(thread_id=thread_id)
                if isinstance(raw_remote, list):
                    remote_rows = [r for r in raw_remote if isinstance(r, dict)]
            except Exception:
                remote_rows = []

        if not local_rows and not remote_rows:
            return []
        return _merge_proposal_lists(local_rows, remote_rows, thread_id=thread_id, limit=limit)

    page_cache = _PageHtmlCache()
    effective_pair_token = pair_token if pair_token is not None else secrets.token_hex(32)
    effective_session_token = session_token if session_token is not None else secrets.token_hex(32)
    enforce_pair_token = bool(require_pair_token)

    def _pair_session_required() -> bool:
        if pair_requires_session is not None:
            return bool(pair_requires_session)
        return bool(enforce_pair_token and sys.platform.startswith("linux"))

    class WebHandler(BaseHTTPRequestHandler):
        # Suppress default access logging (daemon log already captures lifecycle).
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(
            self,
            status: int,
            payload: Any,
            *,
            extra_headers: list[tuple[str, str]] | None = None,
        ) -> None:
            body = json.dumps(payload, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            _security_headers(self)
            if extra_headers:
                for hk, hv in extra_headers:
                    self.send_header(hk, hv)
            self.end_headers()
            self.wfile.write(body)

        def _send_text(
            self,
            status: int,
            body: str,
            ctype: str = "text/plain; charset=utf-8",
            *,
            sandbox: bool = False,
        ) -> None:
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            if sandbox:
                _sandbox_security_headers(self)
            else:
                _security_headers(self)
            self.end_headers()
            self.wfile.write(data)

        def _send_bytes(
            self,
            status: int,
            data: bytes,
            ctype: str,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            _security_headers(self)
            self.end_headers()
            self.wfile.write(data)

        def _send_empty(self, status: int, ctype: str = "text/plain") -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", "0")
            _security_headers(self)
            self.end_headers()

        def _has_valid_session(self) -> bool:
            cookie_val = _extract_cookie_value(self.headers.get("Cookie"), _SESSION_COOKIE_NAME)
            return (
                isinstance(cookie_val, str)
                and bool(cookie_val)
                and secrets.compare_digest(cookie_val, effective_session_token)
            )

        def _require_linux_session(self) -> bool:
            if _pair_session_required() and not self._has_valid_session():
                self._send_json(
                    401,
                    {
                        "ok": False,
                        "error": "Session authentication required.",
                        "unlock_hint": _LINUX_PAIR_UNLOCK_HINT,
                    },
                )
                return False
            return True

        def _check_origin(self, *, require_origin: bool = False) -> bool:
            origin = self.headers.get("Origin")
            if require_origin and not origin:
                self._send_json(403, {"error": "origin required"})
                return False
            if origin is None:
                return True

            try:
                parsed = urlsplit(origin.strip())
                origin_port = parsed.port if parsed.port is not None else 80
            except ValueError:
                self._send_json(403, {"error": "origin not allowed"})
                return False

            origin_host, netloc_port = _extract_host_and_port(parsed.netloc)
            expected_port = getattr(self.server, "server_port", None)
            if (
                parsed.scheme.lower() != "http"
                or parsed.username is not None
                or parsed.password is not None
                or parsed.path
                or parsed.query
                or parsed.fragment
                or origin_host not in ALLOWED_HOSTS
                or (netloc_port is not None and netloc_port != origin_port)
                or (expected_port is not None and origin_port != expected_port)
            ):
                self._send_json(403, {"error": "origin not allowed"})
                return False
            return True

        def _check_host(self, *, require_origin: bool = False) -> bool:
            host, host_port = _extract_host_and_port(self.headers.get("Host"))
            expected_port = getattr(self.server, "server_port", None)
            if host not in ALLOWED_HOSTS or (
                host_port is not None and expected_port is not None and host_port != expected_port
            ):
                self._send_json(403, {"error": "host not allowed"})
                return False
            return self._check_origin(require_origin=require_origin)

        def _check_fetch_metadata(self, path: str) -> bool:
            if not (path == "/api" or path.startswith("/api/")):
                return True
            sec_site = self.headers.get("Sec-Fetch-Site")
            if sec_site is not None and sec_site.strip().lower() != "same-origin":
                self._send_json(403, {"error": "cross-origin fetch rejected"})
                return False
            sec_mode = self.headers.get("Sec-Fetch-Mode")
            if sec_mode is not None and sec_mode.strip().lower() == "no-cors":
                self._send_json(403, {"error": "no-cors fetch mode rejected"})
                return False
            return True

        def _check_json_content_type(self) -> bool:
            raw_ct = self.headers.get("Content-Type") or ""
            media_type = raw_ct.split(";", 1)[0].strip().lower()
            if media_type != "application/json":
                self._send_json(
                    415, {"ok": False, "error": "Content-Type must be application/json"}
                )
                return False
            return True

        def _read_json_body(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length") or "0"
            try:
                length = int(raw_len)
            except ValueError as exc:
                raise _BodyParseError(400, "invalid Content-Length") from exc
            if length < 0:
                raise _BodyParseError(400, "invalid Content-Length")
            if length == 0:
                return {}
            if length > MAX_POST_BODY_BYTES:
                raise _BodyParseError(413, "request body too large")
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise _BodyParseError(400, "invalid JSON body") from exc
            if not isinstance(data, dict):
                raise _BodyParseError(400, "JSON body must be an object")
            return data

        def _check_mutating_guards(self, path: str, *, require_json: bool) -> bool:
            if not self._check_host(require_origin=True):
                return False
            if not self._check_fetch_metadata(path):
                return False
            if self.headers.get("X-Syke-Local") != "1":
                self._send_json(403, {"error": "missing local header"})
                return False

            if path.startswith("/api/") and path != "/api/session":
                if not self._require_linux_session():
                    return False
                provided_token = self.headers.get("X-Syke-Pair-Token")
                if enforce_pair_token or provided_token is not None:
                    if not isinstance(provided_token, str) or not secrets.compare_digest(
                        provided_token, effective_pair_token
                    ):
                        self._send_json(403, {"error": "missing or invalid pair token"})
                        return False

            if require_json and path.startswith("/api/") and not self._check_json_content_type():
                return False
            return True

        def do_DELETE(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path
            if not self._check_mutating_guards(path, require_json=False):
                return
            try:
                m_thread = re.match(r"^/api/threads/([^/]+)$", path)
                if m_thread:
                    tid = m_thread.group(1).strip()
                    if not _THREAD_ID_RE.fullmatch(tid):
                        self._send_json(400, {"ok": False, "error": "invalid thread id"})
                        return
                    thread_runner.stop_thread(tid)
                    deleted = effective_thread_manager.delete_thread(tid)
                    if not deleted:
                        self._send_json(404, {"ok": False, "error": "thread not found"})
                        return
                    self._send_json(200, {"ok": True, "thread_id": tid, "deleted": True})
                    return
                self._send_json(404, {"error": "not found"})
            except Exception as exc:
                logger.error("web: DELETE handler error: %s", exc, extra={"tag": "WEB"})
                try:
                    self._send_json(500, {"error": str(exc)})
                except Exception:
                    pass

        def do_POST(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path
            if not self._check_mutating_guards(path, require_json=True):
                return

            try:
                self._route_post(path)
            except _BodyParseError as exc:
                self._send_json(exc.status, {"ok": False, "error": str(exc)})
            except Exception as exc:
                logger.error("web: POST handler error: %s", exc, extra={"tag": "WEB"})
                try:
                    self._send_json(500, {"error": str(exc)})
                except Exception:
                    pass

        def _route_post(self, path: str) -> None:
            body = self._read_json_body()

            if path == "/api/session":
                provided = body.get("token")
                if (
                    not isinstance(provided, str)
                    or not provided
                    or not secrets.compare_digest(provided, effective_session_token)
                ):
                    self._send_json(
                        401,
                        {
                            "ok": False,
                            "authenticated": False,
                            "error": "invalid session token",
                        },
                    )
                    return
                cookie_hdr = (
                    f"{_SESSION_COOKIE_NAME}={effective_session_token}; "
                    "HttpOnly; SameSite=Strict; Path=/"
                )
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "authenticated": True,
                        "pair_token": effective_pair_token,
                    },
                    extra_headers=[("Set-Cookie", cookie_hdr)],
                )
                return

            if path == "/api/peers/ping":
                from syke.net.ask_remote import RemotePeerError, ping_peers_live

                peer_raw = body.get("peer")
                peer_needle = (
                    str(peer_raw).strip()
                    if isinstance(peer_raw, str) and peer_raw.strip()
                    else None
                )
                try:
                    results = ping_peers_live(
                        peer_needle=peer_needle,
                        user_id=user_id,
                        timeout_s=2.5,
                        allow_ipc_fallback=False,
                    )
                except RemotePeerError as exc:
                    status = 404 if exc.code == "PEER_NOT_FOUND" else 400
                    self._send_json(status, {"ok": False, "error": str(exc), "code": exc.code})
                    return
                self._send_json(200, {"ok": True, "peers": results})
                return

            if path == "/api/ask/start":
                question = str(body.get("question") or "").strip()
                if not question:
                    self._send_json(400, {"ok": False, "error": "question is required"})
                    return
                if len(question) > LOCAL_ASK_MAX_PROMPT_CHARS:
                    self._send_json(
                        400,
                        {
                            "ok": False,
                            "error": (
                                f"question exceeds {LOCAL_ASK_MAX_PROMPT_CHARS} character limit"
                            ),
                        },
                    )
                    return

                raw_thinking = body.get("thinking_level")
                thinking_level: str | None = None
                if raw_thinking is not None and str(raw_thinking).strip():
                    cand = str(raw_thinking).strip().lower()
                    if cand not in THINKING_LEVELS:
                        self._send_json(
                            400,
                            {
                                "ok": False,
                                "error": (
                                    f"invalid thinking_level {raw_thinking!r}; "
                                    f"expected one of: {', '.join(THINKING_LEVELS)}"
                                ),
                            },
                        )
                        return
                    thinking_level = cand

                page_context = (
                    body.get("page_context") if isinstance(body.get("page_context"), dict) else None
                )
                conversation = (
                    body.get("conversation") if isinstance(body.get("conversation"), list) else None
                )
                target_raw = str(body.get("target") or "local").strip()
                raw_peer_pubkey = body.get("peer_pubkey")
                peer_pubkey = (
                    raw_peer_pubkey.strip()
                    if isinstance(raw_peer_pubkey, str) and raw_peer_pubkey.strip()
                    else ""
                )

                if (not target_raw or target_raw.lower() == "local") and not peer_pubkey:
                    try:
                        started = ask_mgr.start_local_ask(
                            question=question,
                            page_context=page_context,
                            conversation=conversation,
                            thinking_level=thinking_level,
                        )
                    except _AskConcurrencyError as exc:
                        self._send_json(429, {"ok": False, "error": str(exc)})
                        return
                    except ValueError as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                        return
                    self._send_json(200, started)
                    return

                from syke.net.ask_remote import RemotePeerError, send_remote_peer_ask

                peer_needle = peer_pubkey or target_raw
                try:
                    job = send_remote_peer_ask(
                        peer_needle=peer_needle,
                        question=question,
                        user_id=user_id,
                        wait_s=0.0,
                        ack_timeout_s=0.0,
                        queue_if_asleep=True,
                        allow_ipc_fallback=False,
                        page_context=page_context,
                        conversation=conversation,
                        thinking_level=thinking_level,
                    )
                except RemotePeerError as exc:
                    status = 404 if exc.code == "PEER_NOT_FOUND" else 400
                    self._send_json(status, {"ok": False, "error": str(exc), "code": exc.code})
                    return

                self._send_json(
                    200,
                    {
                        "ok": True,
                        "job_id": str(job.get("job_id") or ""),
                        "target": "peer",
                        "target_name": str(job.get("target_name") or target_raw),
                        "status": str(job.get("status") or "queued"),
                    },
                )
                return

            if path == "/api/ask/cancel":
                job_id = str(body.get("job_id") or body.get("id") or "").strip()
                if not job_id:
                    self._send_json(400, {"ok": False, "error": "job_id is required"})
                    return
                if job_id.startswith("l_ask_"):
                    snap = ask_mgr.cancel(job_id)
                    if snap is None:
                        self._send_json(404, {"ok": False, "error": "ask job not found"})
                    else:
                        self._send_json(200, snap)
                    return

                snap = _cancel_outbound_remote_job(job_id, user_id, poke_net_fn=poke_net_fn)
                if snap is None:
                    self._send_json(404, {"ok": False, "error": "ask job not found"})
                else:
                    self._send_json(200, snap)
                return

            if path == "/api/threads":
                raw_tid = body.get("thread_id")
                tid_opt: str | None = None
                if isinstance(raw_tid, str) and raw_tid.strip():
                    cand_tid = raw_tid.strip()
                    if not _THREAD_ID_RE.fullmatch(cand_tid):
                        self._send_json(400, {"ok": False, "error": "invalid thread_id"})
                        return
                    tid_opt = cand_tid
                title = str(body.get("title") or "").strip()
                space_id = str(body.get("space_id") or "").strip().lower()
                target_peer = str(body.get("target_peer") or "").strip()
                if target_peer.lower() == "local":
                    target_peer = ""
                raw_kind = str(body.get("target_kind") or "").strip().lower()
                if raw_kind and raw_kind not in {"local", "peer"}:
                    self._send_json(
                        400, {"ok": False, "error": "invalid target_kind; expected local or peer"}
                    )
                    return
                target_kind = raw_kind or ("peer" if target_peer else "local")
                if target_kind == "local":
                    target_peer = ""
                thread = effective_thread_manager.create_thread(
                    thread_id=tid_opt,
                    title=title,
                    space_id=space_id,
                    target_kind=target_kind,
                    target_peer=target_peer,
                )
                self._send_json(200, {"ok": True, "thread": thread})
                return

            m_thread_msg = re.match(r"^/api/threads/([^/]+)/message$", path)
            if m_thread_msg:
                tid = m_thread_msg.group(1).strip()
                if not _THREAD_ID_RE.fullmatch(tid):
                    self._send_json(400, {"ok": False, "error": "invalid thread id"})
                    return
                raw_thinking = body.get("thinking_level")
                thinking_level_t: str | None = None
                if raw_thinking is not None and str(raw_thinking).strip():
                    cand = str(raw_thinking).strip().lower()
                    if cand not in THINKING_LEVELS:
                        self._send_json(
                            400,
                            {
                                "ok": False,
                                "error": (
                                    f"invalid thinking_level {raw_thinking!r}; "
                                    f"expected one of: {', '.join(THINKING_LEVELS)}"
                                ),
                            },
                        )
                        return
                    thinking_level_t = cand
                page_ctx_t = (
                    body.get("page_context") if isinstance(body.get("page_context"), dict) else None
                )
                status, payload = thread_runner.send_message(
                    tid,
                    text=str(body.get("text") or ""),
                    mode=str(body.get("mode") or "auto"),
                    space_id=str(body.get("space_id") or "").strip() or None,
                    thinking_level=thinking_level_t,
                    target_peer=str(body.get("target_peer") or "").strip() or None,
                    page_context=page_ctx_t,
                )
                self._send_json(status, payload)
                return

            m_thread_stop = re.match(r"^/api/threads/([^/]+)/stop$", path)
            if m_thread_stop:
                tid = m_thread_stop.group(1).strip()
                if not _THREAD_ID_RE.fullmatch(tid):
                    self._send_json(400, {"ok": False, "error": "invalid thread id"})
                    return
                if effective_thread_manager.get_thread(tid) is None:
                    self._send_json(404, {"ok": False, "error": "thread not found"})
                    return
                self._send_json(200, thread_runner.stop_thread(tid))
                return

            m_prop_approve = re.match(r"^/api/runtime/proposals/([^/]+)/approve$", path)
            if m_prop_approve:
                pid = m_prop_approve.group(1).strip()
                if not _PROPOSAL_ID_RE.fullmatch(pid):
                    self._send_json(400, {"ok": False, "error": "invalid proposal id"})
                    return
                approve_fn = _get_control_handler("approve")
                if approve_fn is None:
                    self._send_json(503, {"ok": False, "error": "runtime control not configured"})
                    return
                raw_api_key = body.get("api_key")
                api_key = raw_api_key.strip() if isinstance(raw_api_key, str) else ""
                raw_oauth_code = body.get("oauth_code")
                oauth_code = raw_oauth_code.strip() if isinstance(raw_oauth_code, str) else ""
                try:
                    res = approve_fn(pid, api_key=api_key, oauth_code=oauth_code)
                except LookupError as exc:
                    self._send_json(
                        404,
                        {
                            "ok": False,
                            "error": _safe_control_error(exc, api_key, oauth_code)
                            or "proposal not found",
                        },
                    )
                    return
                except ValueError as exc:
                    self._send_json(
                        400,
                        {"ok": False, "error": _safe_control_error(exc, api_key, oauth_code)},
                    )
                    return
                except Exception:
                    logger.error(
                        "web: runtime proposal approve failed for %s", pid, extra={"tag": "WEB"}
                    )
                    self._send_json(500, {"ok": False, "error": "runtime control action failed"})
                    return
                status, payload = _normalize_runtime_control_result(res)
                self._send_json(status, payload)
                return

            m_prop_reject = re.match(r"^/api/runtime/proposals/([^/]+)/reject$", path)
            if m_prop_reject:
                pid = m_prop_reject.group(1).strip()
                if not _PROPOSAL_ID_RE.fullmatch(pid):
                    self._send_json(400, {"ok": False, "error": "invalid proposal id"})
                    return
                reject_fn = _get_control_handler("reject")
                if reject_fn is None:
                    self._send_json(503, {"ok": False, "error": "runtime control not configured"})
                    return
                try:
                    res = reject_fn(pid)
                except LookupError as exc:
                    self._send_json(404, {"ok": False, "error": str(exc) or "proposal not found"})
                    return
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc) or "invalid request"})
                    return
                except Exception:
                    logger.error(
                        "web: runtime proposal reject failed for %s", pid, extra={"tag": "WEB"}
                    )
                    self._send_json(500, {"ok": False, "error": "runtime control action failed"})
                    return
                status, payload = _normalize_runtime_control_result(res)
                self._send_json(status, payload)
                return

            m_prop_oauth = re.match(r"^/api/runtime/proposals/([^/]+)/oauth-input$", path)
            if m_prop_oauth:
                pid = m_prop_oauth.group(1).strip()
                if not _PROPOSAL_ID_RE.fullmatch(pid):
                    self._send_json(400, {"ok": False, "error": "invalid proposal id"})
                    return
                oauth_fn = _get_control_handler("oauth_input")
                if oauth_fn is None:
                    self._send_json(503, {"ok": False, "error": "runtime control not configured"})
                    return
                raw_value = body.get("value")
                value = raw_value.strip() if isinstance(raw_value, str) else ""
                if not value:
                    self._send_json(400, {"ok": False, "error": "value is required"})
                    return
                try:
                    res = oauth_fn(pid, value)
                except LookupError as exc:
                    self._send_json(
                        404,
                        {
                            "ok": False,
                            "error": _safe_control_error(exc, value) or "proposal not found",
                        },
                    )
                    return
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": _safe_control_error(exc, value)})
                    return
                except Exception:
                    logger.error(
                        "web: runtime proposal oauth-input failed for %s",
                        pid,
                        extra={"tag": "WEB"},
                    )
                    self._send_json(500, {"ok": False, "error": "runtime control action failed"})
                    return
                status, payload = _normalize_runtime_control_result(res)
                self._send_json(status, payload)
                return

            if path == "/api/pair/start":
                raw_target = body.get("target")
                target = (
                    str(raw_target).strip().lower()
                    if isinstance(raw_target, str) and raw_target.strip()
                    else "mobile"
                )
                try:
                    self._send_json(200, pair_mgr.start_session(target=target))
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                except PermissionError as exc:
                    self._send_json(403, {"ok": False, "error": str(exc)})
                return

            if path == "/api/pair/decision":
                sid = str(body.get("session_id") or "")
                approve = bool(body.get("approve"))
                snap = pair_mgr.decide(sid, approve=approve)
                if snap is None:
                    self._send_json(404, {"ok": False, "error": "session not found"})
                else:
                    self._send_json(200, snap)
                return

            if path == "/api/pair/cancel":
                sid = str(body.get("session_id") or "")
                snap = pair_mgr.cancel(sid)
                self._send_json(200, snap or {"ok": True, "state": "cancelled"})
                return

            m_page_delete = re.match(r"^/api/pages/([^/]+)/delete$", path)
            if m_page_delete:
                status, payload = delete_saved_page(
                    m_page_delete.group(1),
                    user_id,
                    page_cache,
                    poke_net_fn=poke_net_fn,
                )
                self._send_json(status, payload)
                return

            self._send_json(404, {"error": "not found"})

        def do_GET(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path
            if not self._check_host():
                return
            if not self._check_fetch_metadata(path):
                return
            try:
                self._route()
            except Exception as exc:
                logger.error("web: handler error: %s", exc, extra={"tag": "WEB"})
                try:
                    self._send_json(500, {"error": "internal error"})
                except Exception:
                    pass

        def _handle_sse_events(self, qs: dict[str, list[str]]) -> None:
            if not self._require_linux_session():
                return
            raw_last_id = self.headers.get("Last-Event-ID")
            if not raw_last_id:
                raw_last_id = (qs.get("last_event_id") or [""])[0]
            last_event_id: int | None = None
            if raw_last_id and str(raw_last_id).strip():
                try:
                    parsed = int(str(raw_last_id).strip())
                    if parsed > 0:
                        last_event_id = parsed
                except ValueError:
                    last_event_id = None

            bus = effective_thread_manager.event_bus
            sub = bus.subscribe(last_event_id=last_event_id)
            if sub is None:
                self._send_json(
                    503,
                    {
                        "ok": False,
                        "error": (
                            f"SSE client limit reached (max {MAX_SSE_CLIENTS}) or shutting down"
                        ),
                    },
                )
                return

            client_q, replay = sub
            self.close_connection = True
            try:
                try:
                    self.connection.settimeout(_SSE_WRITE_TIMEOUT_S)
                except OSError:
                    pass
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.send_header("X-Accel-Buffering", "no")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Cross-Origin-Opener-Policy", "same-origin")
                self.end_headers()

                def _emit(rec: dict[str, Any]) -> None:
                    ev_id = rec.get("id", "")
                    ev_type = str(rec.get("type") or "message").replace("\r", "").replace("\n", "")
                    data_str = json.dumps(rec.get("data", {}), default=str, separators=(",", ":"))
                    frame = f"id: {ev_id}\nevent: {ev_type}\ndata: {data_str}\n\n".encode()
                    self.wfile.write(frame)
                    self.wfile.flush()

                if replay:
                    for rec in replay:
                        _emit(rec)
                else:
                    self.wfile.write(b": connected\n\n")
                    self.wfile.flush()

                while not bus.shutdown_event.is_set():
                    try:
                        item = client_q.get(timeout=_SSE_KEEPALIVE_S)
                    except queue.Empty:
                        if bus.shutdown_event.is_set():
                            break
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        continue
                    if item is None:
                        break
                    _emit(item)
            except (
                BrokenPipeError,
                ConnectionResetError,
                ConnectionAbortedError,
                TimeoutError,
                OSError,
            ):
                return
            finally:
                bus.unsubscribe(client_q)

        def _route(self) -> None:
            parts = urlsplit(self.path)
            path = parts.path
            qs = parse_qs(parts.query)

            if path == "/" or path == "/index.html":
                if not html_path.exists():
                    self._send_text(500, "UI bundle missing")
                    return
                raw_html = html_path.read_text(encoding="utf-8")
                if _pair_session_required() and not self._has_valid_session():
                    html_body = _strip_pair_token_meta(raw_html)
                else:
                    html_body = _inject_pair_token_meta(raw_html, effective_pair_token)
                self._send_text(200, html_body, ctype="text/html; charset=utf-8")
                return

            if path == "/sse-worker.js":
                self._send_text(
                    200,
                    _SSE_WORKER_JS,
                    ctype="application/javascript; charset=utf-8",
                )
                return

            if path == "/api/events":
                self._handle_sse_events(qs)
                return

            if path == "/sandbox/frame.html":
                frame_path = _sandbox_frame_path()
                if frame_path is None:
                    self._send_text(404, "sandbox frame missing")
                    return
                self._send_text(
                    200,
                    frame_path.read_text(encoding="utf-8"),
                    ctype="text/html; charset=utf-8",
                    sandbox=True,
                )
                return

            if path == "/favicon.ico":
                ico_path = _viewer_asset_path("favicon.ico")
                if ico_path is not None:
                    self._send_bytes(200, ico_path.read_bytes(), "image/x-icon")
                    return
                self._send_empty(204, "image/x-icon")
                return

            if path == "/icon.svg":
                svg_path = _viewer_asset_path("icon.svg")
                if svg_path is None:
                    self._send_empty(404, "image/svg+xml")
                    return
                self._send_bytes(200, svg_path.read_bytes(), "image/svg+xml")
                return

            if path == "/apple-touch-icon.png":
                png_path = _viewer_asset_path("apple-touch-icon.png")
                if png_path is None:
                    self._send_empty(404, "image/png")
                    return
                self._send_bytes(200, png_path.read_bytes(), "image/png")
                return

            if path == "/api/session":
                authenticated = self._has_valid_session()
                payload: dict[str, Any] = {
                    "ok": True,
                    "authenticated": authenticated,
                    "pair_requires_session": _pair_session_required(),
                }
                if authenticated:
                    payload["pair_token"] = effective_pair_token
                self._send_json(200, payload)
                return

            if path == "/api/health":
                self._send_json(200, query_health(db_path_factory(), user_id))
                return

            if path == "/api/pages":
                if not self._require_linux_session():
                    return
                self._send_json(200, query_pages(user_id))
                return

            m_page = re.match(r"^/api/pages/([^/]+)/content$", path)
            if m_page:
                if not self._require_linux_session():
                    return
                status, payload = query_page_content(m_page.group(1), page_cache)
                self._send_json(status, payload)
                return

            if path == "/api/peers":
                if not self._require_linux_session():
                    return
                self._send_json(200, query_peers())
                return

            if path == "/api/ask/status":
                if not self._require_linux_session():
                    return
                job_id = (qs.get("id") or [""])[0].strip()
                if not job_id:
                    self._send_json(400, {"ok": False, "error": "id is required"})
                    return
                if job_id.startswith("l_ask_"):
                    snap = ask_mgr.get_status(job_id)
                    if snap is None:
                        self._send_json(404, {"ok": False, "error": "ask job not found"})
                    else:
                        self._send_json(200, snap)
                    return

                from syke.net.outbox import NetOutboxDB

                job = NetOutboxDB().get_remote_job(job_id)
                if job is None:
                    self._send_json(404, {"ok": False, "error": "ask job not found"})
                else:
                    self._send_json(200, _format_remote_job_status(job))
                return

            if path == "/api/current-graph":
                self._send_json(200, query_current_graph(db_path_factory(), user_id))
                return

            if path == "/api/timeline":
                end_iso = (qs.get("end") or [datetime.now(UTC).isoformat()])[0]
                try:
                    days = float((qs.get("days") or ["7"])[0])
                except ValueError:
                    days = 7.0
                # Clamp: 5 minutes up to 2 years for long-horizon timelines.
                days = max(5 / 1440, min(730.0, days))
                self._send_json(200, query_timeline(user_id, end_iso, days=days))
                return

            m = re.match(r"^/api/cycle/([A-Za-z0-9_.:-]+)$", path)
            if m:
                summary_param = ((qs.get("summary") or ["0"])[0]).lower()
                summary = summary_param in {"1", "true", "yes", "memory"}
                detail = query_cycle(user_id, m.group(1), summary=summary)
                if detail is None:
                    self._send_json(404, {"error": "cycle not found"})
                else:
                    self._send_json(200, detail)
                return

            m = re.match(r"^/api/ask/([A-Za-z0-9_.:-]{6,128})$", path)
            if m:
                summary_param = ((qs.get("summary") or ["0"])[0]).lower()
                summary = summary_param in {"1", "true", "yes", "memory"}
                detail = query_ask(user_id, m.group(1), summary=summary)
                if detail is None:
                    self._send_json(404, {"error": "ask not found"})
                else:
                    self._send_json(200, detail)
                return

            if path == "/api/log/tail":
                if not self._require_linux_session():
                    return
                try:
                    lines = max(1, min(LOG_LINES_MAX, int((qs.get("lines") or ["200"])[0])))
                except ValueError:
                    lines = 200
                self._send_json(200, query_log_tail(lines))
                return

            if path == "/api/spaces":
                if not self._require_linux_session():
                    return
                self._send_json(200, {"ok": True, "spaces": _load_spaces_list()})
                return

            if path == "/api/threads":
                if not self._require_linux_session():
                    return
                raw_limit = (qs.get("limit") or ["40"])[0]
                try:
                    limit = max(1, min(200, int(raw_limit)))
                except ValueError:
                    limit = 40
                space_filter = (qs.get("space_id") or [""])[0].strip().lower() or None
                threads = effective_thread_manager.list_threads(limit=limit, space_id=space_filter)
                for th in threads:
                    th["active"] = thread_runner.is_active(str(th.get("id") or ""))
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "threads": threads,
                        "spaces": _load_spaces_list(),
                        "this_machine": _this_machine_name(),
                    },
                )
                return

            m_thread = re.match(r"^/api/threads/([^/]+)$", path)
            if m_thread:
                if not self._require_linux_session():
                    return
                tid = m_thread.group(1).strip()
                if not _THREAD_ID_RE.fullmatch(tid):
                    self._send_json(400, {"ok": False, "error": "invalid thread id"})
                    return
                thread = effective_thread_manager.get_thread(tid)
                if thread is None:
                    self._send_json(404, {"ok": False, "error": "thread not found"})
                    return
                messages = effective_thread_manager.get_messages(tid)
                workers = thread_runner.list_workers(tid)
                proposals = _list_proposals(thread_id=tid, limit=20)
                active = thread_runner.is_active(tid)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "thread": thread,
                        "messages": messages,
                        "workers": workers,
                        "proposals": proposals,
                        "active": active,
                    },
                )
                return

            if path == "/api/runtime/proposals":
                if not self._require_linux_session():
                    return
                thread_filter = (qs.get("thread_id") or [""])[0].strip() or None
                if thread_filter is not None and not _THREAD_ID_RE.fullmatch(thread_filter):
                    self._send_json(400, {"ok": False, "error": "invalid thread_id"})
                    return
                raw_limit = (qs.get("limit") or ["20"])[0]
                try:
                    limit = max(1, min(100, int(raw_limit)))
                except ValueError:
                    limit = 20
                proposals = _list_proposals(thread_id=thread_filter, limit=limit)
                self._send_json(200, {"ok": True, "proposals": proposals})
                return

            if path == "/api/pair/status":
                if not self._require_linux_session():
                    return
                sid = (qs.get("id") or [""])[0]
                snap = pair_mgr.get_status(sid)
                if snap is None:
                    self._send_json(404, {"ok": False, "error": "session not found"})
                else:
                    self._send_json(200, snap)
                return

            self._send_json(404, {"error": "not found"})

    WebHandler._pair_mgr = pair_mgr  # type: ignore[attr-defined]
    WebHandler._thread_manager = effective_thread_manager  # type: ignore[attr-defined]
    WebHandler._thread_runner = thread_runner  # type: ignore[attr-defined]
    WebHandler._runtime_control_handlers = control_handlers  # type: ignore[attr-defined]
    WebHandler._runtime_control_lock = control_lock  # type: ignore[attr-defined]
    return WebHandler


# ─── Server lifecycle ────────────────────────────────────────────────────────


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class SykeWebServer:
    """Local loopback Syke web UI & API server. Runs in a daemon thread."""

    def __init__(
        self,
        user_id: str,
        port: int,
        html_path: Path,
        *,
        local_ask_fn: Callable[..., tuple[str, dict[str, object]]] | None = None,
        pair_requires_session: bool | None = None,
        ask_max_parallel: int | None = None,
        poke_net_fn: Callable[[], None] | None = None,
        thread_manager: ThreadManager | None = None,
        worker_manager: WorkerManager | None = None,
        peer_ask_fn: Callable[..., dict[str, Any]] | None = None,
    ):
        self.user_id = user_id
        self.port = port
        self.html_path = html_path
        self.local_ask_fn = local_ask_fn
        self.pair_requires_session = pair_requires_session
        self.ask_max_parallel = ask_max_parallel
        self.poke_net_fn = poke_net_fn
        self._thread_manager: ThreadManager | None = thread_manager
        self.worker_manager = worker_manager
        self.peer_ask_fn = peer_ask_fn
        self.web_pair_token = secrets.token_hex(32)
        self.web_session_token = secrets.token_hex(32)
        self._session_token_path: Path | None = None
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None
        self._runtime_control_lock = threading.Lock()
        self._runtime_control_handlers: dict[str, Callable[..., Any] | None] = {
            "approve": None,
            "reject": None,
            "oauth_input": None,
            "list_remote": None,
        }

    def set_runtime_control_handlers(
        self,
        *,
        approve: Callable[..., Any] | None = None,
        reject: Callable[..., Any] | None = None,
        oauth_input: Callable[..., Any] | None = None,
        list_remote: Callable[..., Any] | None = None,
    ) -> None:
        """Register or replace local runtime control approval callbacks."""
        with self._runtime_control_lock:
            self._runtime_control_handlers["approve"] = approve
            self._runtime_control_handlers["reject"] = reject
            self._runtime_control_handlers["oauth_input"] = oauth_input
            self._runtime_control_handlers["list_remote"] = list_remote

    @property
    def thread_manager(self) -> ThreadManager:
        if self._thread_manager is None:
            self._thread_manager = ThreadManager(user_control_dir(self.user_id) / "threads.sqlite")
        return self._thread_manager

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    def start(self) -> bool:
        try:
            tm = self.thread_manager
            tm.event_bus.reset()
            handler = make_handler(
                self.user_id,
                self.html_path,
                pair_token=self.web_pair_token,
                require_pair_token=True,
                session_token=self.web_session_token,
                pair_requires_session=self.pair_requires_session,
                local_ask_fn=self.local_ask_fn,
                ask_max_parallel=self.ask_max_parallel,
                poke_net_fn=self.poke_net_fn,
                thread_manager=tm,
                worker_manager=self.worker_manager,
                peer_ask_fn=self.peer_ask_fn,
                runtime_control_handlers=self._runtime_control_handlers,
                runtime_control_lock=self._runtime_control_lock,
            )
            # Explicit loopback bind. Refuse to bind to anything else even if env is wrong.
            self._server = _Server(("127.0.0.1", self.port), handler)
        except OSError as exc:
            logger.info("Web server disabled: bind failed on 127.0.0.1:%s (%s)", self.port, exc)
            self._server = None
            return False

        try:
            self._session_token_path = _write_web_session_token(self.web_session_token)
        except OSError as exc:
            logger.warning("Could not persist web session token: %s", exc, extra={"tag": "WEB"})
            self._session_token_path = None

        def _serve() -> None:
            try:
                assert self._server is not None
                self._server.serve_forever(poll_interval=0.05)
            except Exception as exc:  # pragma: no cover - defensive
                logger.error("web server crashed: %s", exc, extra={"tag": "WEB"})

        self._thread = threading.Thread(target=_serve, name="syke-web", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        # Wake all connected SSE clients BEFORE server.shutdown() so active
        # EventSource handlers exit in <50ms instead of blocking shutdown!
        if self._thread_manager is not None:
            try:
                self._thread_manager.event_bus.shutdown()
            except Exception:
                pass
        if self._server is not None:
            try:
                handler_cls = getattr(self._server, "RequestHandlerClass", None)
                tm = getattr(handler_cls, "_thread_manager", None)
                if tm is not None:
                    tm.event_bus.shutdown()
                runner = getattr(handler_cls, "_thread_runner", None)
                if runner is not None:
                    runner.stop_all()
                pair_mgr = getattr(handler_cls, "_pair_mgr", None)
                if pair_mgr is not None:
                    pair_mgr.cancel_active()
            except Exception:
                pass
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception as exc:
                logger.debug("web server shutdown: %s", exc, exc_info=True)
            self._server = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None
        if self._session_token_path is not None:
            try:
                if (
                    self._session_token_path.is_file()
                    and self._session_token_path.read_text(encoding="utf-8").strip()
                    == self.web_session_token
                ):
                    self._session_token_path.unlink(missing_ok=True)
            except OSError:
                pass
            self._session_token_path = None


def web_server_status(port: int, *, timeout: float = 0.25) -> dict[str, Any]:
    """Probe whether the local web server is reachable on 127.0.0.1:port."""
    info: dict[str, Any] = {
        "ok": False,
        "url": f"http://127.0.0.1:{port}/",
        "reachable": False,
        "detail": None,
    }
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(("127.0.0.1", port))
        info["reachable"] = True
        info["ok"] = True
        info["detail"] = f"web server reachable at {info['url']}"
    except OSError as exc:
        info["detail"] = str(exc)
    return info
