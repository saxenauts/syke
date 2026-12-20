"""Persistent conversation threads (`threads.sqlite`) & multiplexed SSE EventBus.

Lives strictly under ``~/.syke/control/threads.sqlite`` (WAL, 0600) — completely
outside ``syke.db`` so ``syke/db.py``'s v3 schema signature and recovery points
stay untouched.

Provides:
  1. Durable Threads + Messages + Workers store shared between local web
     (`127.0.0.1:8765`), CLI, and remote phone/peer sessions (`context_id` == `thread_id`).
  2. Per-thread active-turn tracking so sending a message while Syke is working
     dispatches Pi's native ``steer`` or ``follow_up`` RPC on the live lease
     instead of spawning competing processes or aborting the turn.
  3. ``WebEventBus`` powering one multiplexed ``GET /api/events`` SSE endpoint
     with ``Last-Event-ID`` replay, max client cap, and instant ``shutdown_event``
     teardown (<50ms).
"""

from __future__ import annotations

import json
import logging
import os
import queue
import sqlite3
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from uuid_extensions import uuid7

logger = logging.getLogger(__name__)

MAX_SSE_CLIENTS = 16
_EVENT_RING_SIZE = 200
_CLIENT_QUEUE_SIZE = 128
_MAX_REMOTE_SUBSCRIBERS = 16

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS threads (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    space_id TEXT NOT NULL DEFAULT '',
    session_file TEXT NOT NULL DEFAULT '',
    target_kind TEXT NOT NULL DEFAULT 'local',
    target_peer TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'idle',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    last_preview TEXT NOT NULL DEFAULT '',
    archived INTEGER NOT NULL DEFAULT 0,
    remote_pubkeys_json TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_threads_updated ON threads(archived, updated_at DESC);

CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    role TEXT NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'completed',
    status_message TEXT NOT NULL DEFAULT '',
    target_machine TEXT NOT NULL DEFAULT '',
    origin_device TEXT NOT NULL DEFAULT '',
    job_id TEXT NOT NULL DEFAULT '',
    worker_meta_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_thread_seq ON messages(thread_id, seq ASC);

CREATE TABLE IF NOT EXISTS workers (
    worker_id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'local',
    label TEXT NOT NULL DEFAULT '',
    target_peer TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running',
    status_message TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_workers_thread ON workers(thread_id, created_at ASC);

CREATE TABLE IF NOT EXISTS runtime_proposals (
    id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    title TEXT NOT NULL,
    params_json TEXT NOT NULL DEFAULT '{}',
    needs_api_key INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    result_message TEXT NOT NULL DEFAULT '',
    oauth_url TEXT NOT NULL DEFAULT '',
    oauth_code TEXT NOT NULL DEFAULT '',
    oauth_instructions TEXT NOT NULL DEFAULT '',
    oauth_needs_input INTEGER NOT NULL DEFAULT 0,
    oauth_input_prompt TEXT NOT NULL DEFAULT '',
    origin_machine TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runtime_proposals_thread
    ON runtime_proposals(thread_id, created_at DESC);
"""

_SAFE_PROPOSAL_PARAM_KEYS = frozenset({"needs_api_key", "has_api_key", "requires_api_key"})
_SECRET_PROPOSAL_KEY_MARKERS = (
    "api_key",
    "apikey",
    "token",
    "secret",
    "password",
    "passwd",
    "passphrase",
    "private_key",
    "authorization",
    "credential",
    "bearer",
    "cookie",
)


def _is_secret_proposal_key(key: str) -> bool:
    norm = str(key or "").strip().lower().replace("-", "_")
    if not norm or norm in _SAFE_PROPOSAL_PARAM_KEYS:
        return False
    return any(marker in norm for marker in _SECRET_PROPOSAL_KEY_MARKERS)


def strip_proposal_secrets(value: Any) -> Any:
    """Recursively strip any secret-like fields before persisting or sending proposals."""
    if isinstance(value, dict):
        return {
            str(k): strip_proposal_secrets(v)
            for k, v in value.items()
            if not _is_secret_proposal_key(str(k))
        }
    if isinstance(value, list):
        return [strip_proposal_secrets(item) for item in value]
    return value


class WebEventBus:
    """In-process pub/sub event bus for multiplexed SSE ``GET /api/events``."""

    def __init__(self, *, max_clients: int = MAX_SSE_CLIENTS) -> None:
        self.max_clients = max(1, int(max_clients))
        self._lock = threading.Lock()
        self._next_id = 1
        self._ring: deque[dict[str, Any]] = deque(maxlen=_EVENT_RING_SIZE)
        self._clients: set[queue.Queue[dict[str, Any] | None]] = set()
        self.shutdown_event = threading.Event()

    def publish(self, event_type: str, payload: dict[str, Any]) -> int:
        with self._lock:
            ev_id = self._next_id
            self._next_id += 1
            record = {
                "id": ev_id,
                "type": event_type,
                "ts": time.time(),
                "data": payload,
            }
            self._ring.append(record)
            clients = list(self._clients)

        for q in clients:
            try:
                q.put_nowait(record)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(record)
                except queue.Full:
                    pass
        return ev_id

    def subscribe(
        self,
        *,
        last_event_id: int | None = None,
    ) -> tuple[queue.Queue[dict[str, Any] | None], list[dict[str, Any]]] | None:
        """Register an SSE client queue; returns ``None`` if at ``max_clients``."""
        with self._lock:
            if self.shutdown_event.is_set():
                return None
            if len(self._clients) >= self.max_clients:
                return None
            q: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=_CLIENT_QUEUE_SIZE)
            self._clients.add(q)
            replay: list[dict[str, Any]] = []
            if last_event_id is not None and last_event_id > 0:
                replay = [item for item in self._ring if item["id"] > last_event_id]
            return q, replay

    def unsubscribe(self, q: queue.Queue[dict[str, Any] | None]) -> None:
        with self._lock:
            self._clients.discard(q)

    def shutdown(self) -> None:
        """Immediately wake all connected SSE clients so HTTP server stops in <50ms."""
        self.shutdown_event.set()
        with self._lock:
            clients = list(self._clients)
        for q in clients:
            try:
                q.put_nowait(None)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(None)
                except queue.Full:
                    pass

    def reset(self) -> None:
        self.shutdown_event.clear()

    @property
    def client_count(self) -> int:
        with self._lock:
            return len(self._clients)


class _ActiveTurnState:
    def __init__(self, *, msg_id: str, cancel_event: threading.Event) -> None:
        self.msg_id = msg_id
        self.cancel_event = cancel_event
        self.runtime: Any = None
        self.runtime_detached: bool = False
        self.partial_text: str = ""
        self.status_message: str = "Thinking…"
        self.seq: int = 0
        self.pending_steers: list[tuple[str, str]] = []


class ThreadManager:
    """Durable SQLite thread store + live turn steering + SSE event publishing."""

    def __init__(
        self,
        db_path: Path,
        *,
        event_bus: WebEventBus | None = None,
    ) -> None:
        self.db_path = Path(db_path).expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.event_bus = event_bus if event_bus is not None else WebEventBus()
        self._db_lock = threading.Lock()
        self._active_lock = threading.Lock()
        self._active_turns: dict[str, _ActiveTurnState] = {}
        self._thread_locks: dict[str, threading.Lock] = {}
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=10000;")
        return conn

    def _init_db(self) -> None:
        with self._db_lock:
            conn = self._connect()
            try:
                conn.executescript(_SCHEMA_SQL)
                cols = {
                    str(r["name"]) for r in conn.execute("PRAGMA table_info(threads)").fetchall()
                }
                if "remote_pubkeys_json" not in cols:
                    try:
                        conn.execute(
                            "ALTER TABLE threads "
                            "ADD COLUMN remote_pubkeys_json TEXT NOT NULL DEFAULT '[]'"
                        )
                    except sqlite3.OperationalError as exc:
                        if "duplicate column" not in str(exc).lower():
                            raise
                conn.commit()
            finally:
                conn.close()
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    def get_thread_lock(self, thread_id: str) -> threading.Lock:
        with self._active_lock:
            lock = self._thread_locks.get(thread_id)
            if lock is None:
                lock = threading.Lock()
                self._thread_locks[thread_id] = lock
            return lock

    # ------------------------------------------------------------------
    # Thread CRUD
    # ------------------------------------------------------------------

    def create_thread(
        self,
        *,
        thread_id: str | None = None,
        title: str = "",
        space_id: str = "",
        session_file: str = "",
        target_kind: str = "local",
        target_peer: str = "",
    ) -> dict[str, Any]:
        tid = (thread_id or str(uuid7())).strip()
        now = time.time()
        with self._db_lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO threads
                        (id, title, space_id, session_file, target_kind, target_peer,
                         status, created_at, updated_at, last_preview, archived)
                    VALUES (?, ?, ?, ?, ?, ?, 'idle', ?, ?, '', 0)
                    """,
                    (
                        tid,
                        title.strip()[:120],
                        space_id.strip().lower(),
                        session_file,
                        target_kind,
                        target_peer.strip(),
                        now,
                        now,
                    ),
                )
                conn.commit()
                row = conn.execute("SELECT * FROM threads WHERE id = ?", (tid,)).fetchone()
            finally:
                conn.close()
        data = dict(row) if row is not None else {"id": tid}
        self.event_bus.publish("thread_updated", {"thread": data})
        return data

    def get_thread(self, thread_id: str) -> dict[str, Any] | None:
        with self._db_lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM threads WHERE id = ?", (thread_id,)).fetchone()
            finally:
                conn.close()
        return dict(row) if row is not None else None

    def ensure_thread(
        self,
        thread_id: str | None,
        *,
        title: str = "",
        space_id: str = "",
        target_kind: str = "local",
        target_peer: str = "",
    ) -> dict[str, Any]:
        if thread_id:
            existing = self.get_thread(thread_id)
            if existing is not None:
                return existing
        return self.create_thread(
            thread_id=thread_id,
            title=title,
            space_id=space_id,
            target_kind=target_kind,
            target_peer=target_peer,
        )

    def update_thread(
        self,
        thread_id: str,
        *,
        title: str | None = None,
        space_id: str | None = None,
        session_file: str | None = None,
        status: str | None = None,
        last_preview: str | None = None,
    ) -> dict[str, Any] | None:
        fields: list[str] = ["updated_at = ?"]
        params: list[Any] = [time.time()]
        if title is not None:
            fields.append("title = ?")
            params.append(title.strip()[:120])
        if space_id is not None:
            fields.append("space_id = ?")
            params.append(space_id.strip().lower())
        if session_file is not None:
            fields.append("session_file = ?")
            params.append(str(session_file))
        if status is not None:
            fields.append("status = ?")
            params.append(status)
        if last_preview is not None:
            fields.append("last_preview = ?")
            params.append(last_preview.strip()[:220])
        params.append(thread_id)
        with self._db_lock:
            conn = self._connect()
            try:
                conn.execute(f"UPDATE threads SET {', '.join(fields)} WHERE id = ?", params)
                conn.commit()
                row = conn.execute("SELECT * FROM threads WHERE id = ?", (thread_id,)).fetchone()
            finally:
                conn.close()
        data = dict(row) if row is not None else None
        if data is not None:
            self.event_bus.publish("thread_updated", {"thread": data})
        return data

    def delete_thread(self, thread_id: str) -> bool:
        self.cancel_active_turn(thread_id)
        with self._db_lock:
            conn = self._connect()
            try:
                cur = conn.execute("DELETE FROM threads WHERE id = ?", (thread_id,))
                conn.execute("DELETE FROM workers WHERE thread_id = ?", (thread_id,))
                conn.execute("DELETE FROM runtime_proposals WHERE thread_id = ?", (thread_id,))
                conn.commit()
                deleted = cur.rowcount > 0
            finally:
                conn.close()
        if deleted:
            self.event_bus.publish("thread_deleted", {"thread_id": thread_id})
        return deleted

    def list_threads(
        self,
        *,
        limit: int = 40,
        space_id: str | None = None,
        exclude_local_only_spaces: set[str] | frozenset[str] | None = None,
    ) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit), 200))
        with self._db_lock:
            conn = self._connect()
            try:
                if space_id:
                    rows = conn.execute(
                        "SELECT * FROM threads WHERE archived = 0 AND space_id = ? "
                        "ORDER BY updated_at DESC LIMIT ?",
                        (space_id.strip().lower(), capped),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM threads WHERE archived = 0 ORDER BY updated_at DESC LIMIT ?",
                        (capped,),
                    ).fetchall()
            finally:
                conn.close()
        out = [dict(r) for r in rows]
        if exclude_local_only_spaces:
            out = [t for t in out if (t.get("space_id") or "") not in exclude_local_only_spaces]
        return out

    @staticmethod
    def _parse_remote_subscribers_json(raw: Any) -> list[str]:
        if not raw:
            return []
        try:
            parsed = json.loads(str(raw))
        except (TypeError, ValueError):
            return []
        if not isinstance(parsed, list):
            return []
        seen: set[str] = set()
        out: list[str] = []
        for item in parsed:
            if not isinstance(item, str):
                continue
            pk = item.strip().lower()
            if not pk or len(pk) > 128 or any(ch.isspace() for ch in pk) or pk in seen:
                continue
            seen.add(pk)
            out.append(pk)
        return out[-_MAX_REMOTE_SUBSCRIBERS:]

    def get_remote_subscribers(self, thread_id: str) -> list[str]:
        """Return deduplicated remote peer pubkeys subscribed to updates on ``thread_id``."""
        tid = str(thread_id or "").strip()
        if not tid:
            return []
        with self._db_lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT remote_pubkeys_json FROM threads WHERE id = ?",
                    (tid,),
                ).fetchone()
            finally:
                conn.close()
        if row is None:
            return []
        return self._parse_remote_subscribers_json(row["remote_pubkeys_json"])

    def record_remote_subscriber(self, thread_id: str, pubkey: str) -> list[str]:
        """Persist a lowercased, deduplicated remote peer pubkey subscriber for ``thread_id``."""
        tid = str(thread_id or "").strip()
        if not tid:
            return []
        clean_pk = str(pubkey or "").strip().lower()
        if not clean_pk or len(clean_pk) > 128 or any(ch.isspace() for ch in clean_pk):
            return self.get_remote_subscribers(tid)
        with self._db_lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT remote_pubkeys_json FROM threads WHERE id = ?",
                    (tid,),
                ).fetchone()
                if row is None:
                    return []
                subs = self._parse_remote_subscribers_json(row["remote_pubkeys_json"])
                subs = [pk for pk in subs if pk != clean_pk]
                subs.append(clean_pk)
                subs = subs[-_MAX_REMOTE_SUBSCRIBERS:]
                conn.execute(
                    "UPDATE threads SET remote_pubkeys_json = ? WHERE id = ?",
                    (json.dumps(subs, separators=(",", ":")), tid),
                )
                conn.commit()
            finally:
                conn.close()
        return subs

    # ------------------------------------------------------------------
    # Messages & Workers
    # ------------------------------------------------------------------

    def append_message(
        self,
        thread_id: str,
        *,
        role: str,
        text: str = "",
        status: str = "completed",
        status_message: str = "",
        target_machine: str = "",
        origin_device: str = "",
        job_id: str = "",
        worker_meta: dict[str, Any] | None = None,
        msg_id: str | None = None,
    ) -> dict[str, Any]:
        mid = (msg_id or str(uuid7())).strip()
        now = time.time()
        meta_json = json.dumps(worker_meta or {}, ensure_ascii=False)
        with self._db_lock:
            conn = self._connect()
            try:
                row_seq = conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq "
                    "FROM messages WHERE thread_id = ?",
                    (thread_id,),
                ).fetchone()
                seq = int(row_seq["next_seq"]) if row_seq is not None else 1
                conn.execute(
                    """
                    INSERT INTO messages
                        (id, thread_id, seq, role, text, status, status_message,
                         target_machine, origin_device, job_id, worker_meta_json,
                         created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        mid,
                        thread_id,
                        seq,
                        role,
                        text,
                        status,
                        status_message,
                        target_machine,
                        origin_device,
                        job_id,
                        meta_json,
                        now,
                        now,
                    ),
                )
                preview = text.strip().replace("\n", " ")[:180]
                if role == "user":
                    # Auto-title untitled threads from the first user prompt.
                    conn.execute(
                        """
                        UPDATE threads
                        SET title = CASE WHEN title = '' THEN ? ELSE title END,
                            last_preview = CASE WHEN ? != '' THEN ? ELSE last_preview END,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (preview[:72], preview, preview, now, thread_id),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE threads
                        SET last_preview = CASE WHEN ? != '' THEN ? ELSE last_preview END,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (preview, preview, now, thread_id),
                    )
                conn.commit()
                row = conn.execute("SELECT * FROM messages WHERE id = ?", (mid,)).fetchone()
            finally:
                conn.close()
        return self._format_message_row(row)

    @staticmethod
    def _is_steered_user_row(row: sqlite3.Row) -> bool:
        if str(row["role"] or "").lower() != "user":
            return False
        raw_meta = row["worker_meta_json"] or "{}"
        try:
            meta = json.loads(raw_meta)
        except (TypeError, ValueError):
            meta = {}
        return isinstance(meta, dict) and bool(meta.get("steered") or meta.get("steer"))

    def _bump_assistant_past_steers_in_tx(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        now: float,
    ) -> sqlite3.Row:
        if str(row["role"] or "").lower() != "assistant":
            return row
        thread_id = str(row["thread_id"])
        cur_seq = int(row["seq"])
        later_rows = conn.execute(
            "SELECT id, seq, role, worker_meta_json FROM messages "
            "WHERE thread_id = ? AND seq > ? ORDER BY seq ASC",
            (thread_id, cur_seq),
        ).fetchall()
        if not later_rows:
            return row
        if any(str(r["role"] or "").lower() == "assistant" for r in later_rows):
            return row
        if not any(self._is_steered_user_row(r) for r in later_rows):
            return row
        max_seq = max(int(r["seq"]) for r in later_rows)
        conn.execute(
            "UPDATE messages SET seq = ?, updated_at = ? WHERE id = ? AND thread_id = ?",
            (max_seq + 1, now, row["id"], thread_id),
        )
        updated = conn.execute(
            "SELECT * FROM messages WHERE id = ? AND thread_id = ?",
            (row["id"], thread_id),
        ).fetchone()
        return updated if updated is not None else row

    def bump_message_to_latest_seq(self, thread_id: str, msg_id: str) -> dict[str, Any] | None:
        """Move ``msg_id`` to ``MAX(seq) + 1`` when newer messages were appended mid-turn."""
        now = time.time()
        with self._db_lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM messages WHERE id = ? AND thread_id = ?",
                    (msg_id, thread_id),
                ).fetchone()
                if row is None:
                    return None
                max_row = conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM messages WHERE thread_id = ?",
                    (thread_id,),
                ).fetchone()
                max_seq = int(max_row["max_seq"]) if max_row is not None else 0
                if max_seq > int(row["seq"]):
                    conn.execute(
                        "UPDATE messages SET seq = ?, updated_at = ? "
                        "WHERE id = ? AND thread_id = ?",
                        (max_seq + 1, now, msg_id, thread_id),
                    )
                    conn.commit()
                    row = conn.execute(
                        "SELECT * FROM messages WHERE id = ? AND thread_id = ?",
                        (msg_id, thread_id),
                    ).fetchone()
            finally:
                conn.close()
        return self._format_message_row(row) if row is not None else None

    def update_message(
        self,
        msg_id: str,
        *,
        text: str | None = None,
        status: str | None = None,
        status_message: str | None = None,
        worker_meta: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        fields: list[str] = ["updated_at = ?"]
        now = time.time()
        params: list[Any] = [now]
        if text is not None:
            fields.append("text = ?")
            params.append(text)
        if status is not None:
            fields.append("status = ?")
            params.append(status)
        if status_message is not None:
            fields.append("status_message = ?")
            params.append(status_message)
        if worker_meta is not None:
            fields.append("worker_meta_json = ?")
            params.append(json.dumps(worker_meta, ensure_ascii=False))
        params.append(msg_id)
        with self._db_lock:
            conn = self._connect()
            try:
                conn.execute(f"UPDATE messages SET {', '.join(fields)} WHERE id = ?", params)
                row = conn.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone()
                if (
                    row is not None
                    and status is not None
                    and str(status).strip().lower()
                    in {"completed", "canceled", "cancelled", "failed", "error"}
                ):
                    row = self._bump_assistant_past_steers_in_tx(conn, row, now)
                if row is not None and text:
                    preview = text.strip().replace("\n", " ")[:180]
                    conn.execute(
                        "UPDATE threads SET last_preview = ?, updated_at = ? WHERE id = ?",
                        (preview, now, row["thread_id"]),
                    )
                conn.commit()
            finally:
                conn.close()
        return self._format_message_row(row) if row is not None else None

    def get_messages(
        self,
        thread_id: str,
        *,
        after_seq: int = 0,
        limit: int = 120,
    ) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit), 500))
        with self._db_lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM messages WHERE thread_id = ? AND seq > ? "
                    "ORDER BY seq ASC LIMIT ?",
                    (thread_id, int(after_seq), capped),
                ).fetchall()
            finally:
                conn.close()
        return [self._format_message_row(r) for r in rows]

    @staticmethod
    def _format_message_row(row: sqlite3.Row | None) -> dict[str, Any]:
        if row is None:
            return {}
        d = dict(row)
        raw_meta = d.pop("worker_meta_json", "{}")
        try:
            d["meta"] = json.loads(raw_meta) if raw_meta else {}
        except json.JSONDecodeError:
            d["meta"] = {}
        return d

    def upsert_worker(self, worker: dict[str, Any]) -> None:
        wid = str(worker.get("worker_id") or "").strip()
        if not wid:
            return
        now = time.time()
        with self._db_lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO workers
                        (worker_id, thread_id, kind, label, target_peer, status,
                         status_message, summary, error, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(worker_id) DO UPDATE SET
                        status = excluded.status,
                        status_message = excluded.status_message,
                        summary = excluded.summary,
                        error = excluded.error,
                        updated_at = excluded.updated_at
                    """,
                    (
                        wid,
                        str(worker.get("thread_id") or ""),
                        str(worker.get("kind") or "local"),
                        str(worker.get("label") or ""),
                        str(worker.get("target_peer") or ""),
                        str(worker.get("status") or "running"),
                        str(worker.get("status_message") or ""),
                        str(worker.get("summary") or ""),
                        str(worker.get("error") or ""),
                        float(worker.get("created_at") or now),
                        float(worker.get("updated_at") or now),
                    ),
                )
                conn.commit()
            finally:
                conn.close()
        self.event_bus.publish("worker_update", {"worker": worker})

    def list_workers(self, thread_id: str) -> list[dict[str, Any]]:
        with self._db_lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM workers WHERE thread_id = ? ORDER BY created_at ASC",
                    (thread_id,),
                ).fetchall()
            finally:
                conn.close()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Runtime Control Proposals (never store API keys or tokens!)
    # ------------------------------------------------------------------

    @staticmethod
    def _format_proposal_row(row: sqlite3.Row | None) -> dict[str, Any]:
        if row is None:
            return {}
        d = dict(row)
        raw_params = d.pop("params_json", "{}")
        try:
            parsed = json.loads(raw_params) if raw_params else {}
        except (TypeError, ValueError):
            parsed = {}
        d["params"] = strip_proposal_secrets(parsed) if isinstance(parsed, dict) else {}
        d["needs_api_key"] = bool(d.get("needs_api_key"))
        d["oauth_needs_input"] = bool(d.get("oauth_needs_input"))
        return d

    def create_proposal(
        self,
        thread_id: str,
        action: str,
        title: str,
        params: dict[str, Any],
        *,
        needs_api_key: bool = False,
        origin_machine: str = "",
        ttl_s: float = 900.0,
    ) -> dict[str, Any]:
        """Persist a new pending runtime control proposal (defensively stripping secrets)."""
        pid = f"prop_{uuid7()}"
        now = time.time()
        expires_at = now + float(ttl_s)
        safe_params = strip_proposal_secrets(params if isinstance(params, dict) else {})
        params_json = json.dumps(safe_params, ensure_ascii=False, separators=(",", ":"))
        with self._db_lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO runtime_proposals
                        (id, thread_id, action, title, params_json, needs_api_key,
                         status, result_message, oauth_url, oauth_code,
                         oauth_instructions, oauth_needs_input, oauth_input_prompt,
                         origin_machine, created_at, updated_at, expires_at)
                    VALUES (?, ?, ?, ?, ?, ?, 'pending', '', '', '', '', 0, '', ?, ?, ?, ?)
                    """,
                    (
                        pid,
                        str(thread_id or "").strip(),
                        str(action or "").strip(),
                        str(title or "").strip()[:200],
                        params_json,
                        1 if needs_api_key else 0,
                        str(origin_machine or "").strip()[:120],
                        now,
                        now,
                        expires_at,
                    ),
                )
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM runtime_proposals WHERE id = ?",
                    (pid,),
                ).fetchone()
            finally:
                conn.close()
        return self._format_proposal_row(row)

    def get_proposal(self, proposal_id: str) -> dict[str, Any] | None:
        """Fetch a runtime proposal, auto-expiring pending rows past ``expires_at``."""
        pid = str(proposal_id or "").strip()
        if not pid:
            return None
        now = time.time()
        with self._db_lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM runtime_proposals WHERE id = ?",
                    (pid,),
                ).fetchone()
                if row is None:
                    return None
                if str(row["status"]) == "pending" and now > float(row["expires_at"]):
                    conn.execute(
                        """
                        UPDATE runtime_proposals
                        SET status = 'expired',
                            result_message = CASE
                                WHEN result_message = '' THEN 'Proposal expired'
                                ELSE result_message
                            END,
                            updated_at = ?
                        WHERE id = ? AND status = 'pending'
                        """,
                        (now, pid),
                    )
                    conn.commit()
                    row = conn.execute(
                        "SELECT * FROM runtime_proposals WHERE id = ?",
                        (pid,),
                    ).fetchone()
            finally:
                conn.close()
        return self._format_proposal_row(row) if row is not None else None

    def list_proposals(
        self,
        thread_id: str | None = None,
        *,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """List proposals (auto-expiring stale pending rows).

        When ``thread_id`` is provided, returns the most recent ``limit`` rows ordered
        oldest-to-newest for inline chat rendering. Globally (``thread_id=None``),
        returns newest-first.
        """
        capped = max(1, min(int(limit), 200))
        now = time.time()
        with self._db_lock:
            conn = self._connect()
            try:
                if thread_id is not None:
                    tid = str(thread_id).strip()
                    cur = conn.execute(
                        """
                        UPDATE runtime_proposals
                        SET status = 'expired',
                            result_message = CASE
                                WHEN result_message = '' THEN 'Proposal expired'
                                ELSE result_message
                            END,
                            updated_at = ?
                        WHERE thread_id = ? AND status = 'pending' AND expires_at < ?
                        """,
                        (now, tid, now),
                    )
                    if cur.rowcount:
                        conn.commit()
                    rows = conn.execute(
                        "SELECT * FROM runtime_proposals WHERE thread_id = ? "
                        "ORDER BY created_at DESC LIMIT ?",
                        (tid, capped),
                    ).fetchall()
                    rows = list(reversed(rows))
                else:
                    cur = conn.execute(
                        """
                        UPDATE runtime_proposals
                        SET status = 'expired',
                            result_message = CASE
                                WHEN result_message = '' THEN 'Proposal expired'
                                ELSE result_message
                            END,
                            updated_at = ?
                        WHERE status = 'pending' AND expires_at < ?
                        """,
                        (now, now),
                    )
                    if cur.rowcount:
                        conn.commit()
                    rows = conn.execute(
                        "SELECT * FROM runtime_proposals ORDER BY created_at DESC LIMIT ?",
                        (capped,),
                    ).fetchall()
            finally:
                conn.close()
        return [self._format_proposal_row(r) for r in rows]

    def update_proposal(
        self,
        proposal_id: str,
        *,
        status: str | None = None,
        result_message: str | None = None,
        oauth_url: str | None = None,
        oauth_code: str | None = None,
        oauth_instructions: str | None = None,
        oauth_needs_input: bool | None = None,
        oauth_input_prompt: str | None = None,
    ) -> dict[str, Any] | None:
        """Update status or OAuth metadata on a runtime proposal."""
        pid = str(proposal_id or "").strip()
        if not pid:
            return None
        fields: list[str] = ["updated_at = ?"]
        params: list[Any] = [time.time()]
        if status is not None:
            fields.append("status = ?")
            params.append(str(status).strip())
        if result_message is not None:
            fields.append("result_message = ?")
            params.append(str(result_message))
        if oauth_url is not None:
            fields.append("oauth_url = ?")
            params.append(str(oauth_url))
        if oauth_code is not None:
            fields.append("oauth_code = ?")
            params.append(str(oauth_code))
        if oauth_instructions is not None:
            fields.append("oauth_instructions = ?")
            params.append(str(oauth_instructions))
        if oauth_needs_input is not None:
            fields.append("oauth_needs_input = ?")
            params.append(1 if oauth_needs_input else 0)
        if oauth_input_prompt is not None:
            fields.append("oauth_input_prompt = ?")
            params.append(str(oauth_input_prompt))
        params.append(pid)
        with self._db_lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    f"UPDATE runtime_proposals SET {', '.join(fields)} WHERE id = ?",
                    params,
                )
                conn.commit()
                if cur.rowcount == 0:
                    return None
                row = conn.execute(
                    "SELECT * FROM runtime_proposals WHERE id = ?",
                    (pid,),
                ).fetchone()
            finally:
                conn.close()
        return self._format_proposal_row(row) if row is not None else None

    def claim_proposal_for_apply(self, proposal_id: str) -> tuple[str, dict[str, Any] | None]:
        """Atomically transition a non-expired ``pending`` proposal to ``applying``.

        Returns ``("claimed", proposal)``, ``("not_found", None)``, or
        ``("conflict", current_proposal)``.
        """
        pid = str(proposal_id or "").strip()
        if not pid:
            return "not_found", None
        now = time.time()
        with self._db_lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM runtime_proposals WHERE id = ?",
                    (pid,),
                ).fetchone()
                if row is None:
                    return "not_found", None
                if str(row["status"]) == "pending" and now > float(row["expires_at"]):
                    conn.execute(
                        """
                        UPDATE runtime_proposals
                        SET status = 'expired',
                            result_message = CASE
                                WHEN result_message = '' THEN 'Proposal expired'
                                ELSE result_message
                            END,
                            updated_at = ?
                        WHERE id = ? AND status = 'pending'
                        """,
                        (now, pid),
                    )
                    conn.commit()
                    row = conn.execute(
                        "SELECT * FROM runtime_proposals WHERE id = ?",
                        (pid,),
                    ).fetchone()
                    return "conflict", self._format_proposal_row(row) if row is not None else None
                if str(row["status"]) != "pending":
                    return "conflict", self._format_proposal_row(row)
                conn.execute(
                    "UPDATE runtime_proposals SET status = 'applying', updated_at = ? "
                    "WHERE id = ? AND status = 'pending'",
                    (now, pid),
                )
                conn.commit()
                updated = conn.execute(
                    "SELECT * FROM runtime_proposals WHERE id = ?",
                    (pid,),
                ).fetchone()
            finally:
                conn.close()
        return "claimed", self._format_proposal_row(updated) if updated is not None else None

    # ------------------------------------------------------------------
    # Live Active Turn Tracking (Steer / Follow-Up / Stop)
    # ------------------------------------------------------------------

    def begin_active_turn(
        self,
        thread_id: str,
        *,
        msg_id: str,
        cancel_event: threading.Event,
    ) -> _ActiveTurnState:
        state = _ActiveTurnState(msg_id=msg_id, cancel_event=cancel_event)
        with self._active_lock:
            self._active_turns[thread_id] = state
        self.update_thread(thread_id, status="working")
        return state

    def attach_active_runtime(self, thread_id: str, runtime: Any) -> None:
        if runtime is None:
            with self._active_lock:
                st = self._active_turns.get(thread_id)
                if st is not None:
                    if st.runtime is not None:
                        st.runtime_detached = True
                    st.runtime = None
            return

        pending: list[tuple[str, str]] = []
        with self._active_lock:
            st = self._active_turns.get(thread_id)
            if st is not None:
                st.runtime = runtime
                st.runtime_detached = False
                if st.pending_steers and not st.cancel_event.is_set():
                    pending = list(st.pending_steers)
                    st.pending_steers.clear()

        if pending and getattr(runtime, "is_alive", False):
            for p_msg, p_mode in pending:
                try:
                    if p_mode == "follow_up":
                        runtime.follow_up(p_msg, timeout=5.0)
                    else:
                        runtime.steer(p_msg, timeout=5.0)
                except Exception as exc:
                    logger.debug(
                        "Flushing buffered %s on thread %s failed: %s",
                        p_mode,
                        thread_id,
                        exc,
                    )

    def end_active_turn(self, thread_id: str, *, msg_id: str | None = None) -> None:
        target_msg_id = msg_id
        with self._active_lock:
            st = self._active_turns.get(thread_id)
            if st is not None and (msg_id is None or st.msg_id == msg_id):
                target_msg_id = st.msg_id
                self._active_turns.pop(thread_id, None)
        if target_msg_id:
            now = time.time()
            with self._db_lock:
                conn = self._connect()
                try:
                    row = conn.execute(
                        "SELECT * FROM messages WHERE id = ? AND thread_id = ?",
                        (target_msg_id, thread_id),
                    ).fetchone()
                    if row is not None:
                        bumped = self._bump_assistant_past_steers_in_tx(conn, row, now)
                        if bumped["seq"] != row["seq"]:
                            conn.commit()
                finally:
                    conn.close()
        self.update_thread(thread_id, status="idle")

    def is_thread_active(self, thread_id: str) -> bool:
        with self._active_lock:
            return thread_id in self._active_turns

    def get_active_runtime(self, thread_id: str) -> Any:
        with self._active_lock:
            st = self._active_turns.get(thread_id)
            return st.runtime if st is not None else None

    def steer_active_turn(
        self,
        thread_id: str,
        message: str,
        *,
        mode: str = "steer",
    ) -> bool:
        """Steer or follow-up an active Pi turn on ``thread_id`` without killing it.

        If a turn is active on ``thread_id`` before its runtime finishes attaching,
        buffer ``(message, mode)`` in ``pending_steers`` and return ``True`` so
        ``attach_active_runtime()`` flushes it immediately once ready.
        """
        clean_mode = "follow_up" if mode == "follow_up" else "steer"
        buffered = False
        with self._active_lock:
            st = self._active_turns.get(thread_id)
            if st is None or st.cancel_event.is_set():
                return False
            rt = st.runtime
            msg_id = st.msg_id
            if rt is None:
                if st.runtime_detached:
                    return False
                st.pending_steers.append((message, clean_mode))
                buffered = True

        status_msg = "Steering…" if clean_mode != "follow_up" else "Queued follow-up…"
        if buffered:
            self.event_bus.publish(
                "turn_status",
                {
                    "thread_id": thread_id,
                    "msg_id": msg_id,
                    "status_message": status_msg,
                },
            )
            return True

        if not getattr(rt, "is_alive", False):
            return False
        try:
            if clean_mode == "follow_up":
                rt.follow_up(message, timeout=5.0)
            else:
                rt.steer(message, timeout=5.0)
            self.event_bus.publish(
                "turn_status",
                {
                    "thread_id": thread_id,
                    "msg_id": msg_id,
                    "status_message": status_msg,
                },
            )
            return True
        except Exception as exc:
            logger.debug("Live steer on thread %s failed: %s", thread_id, exc)
            return False

    def cancel_active_turn(self, thread_id: str) -> bool:
        with self._active_lock:
            st = self._active_turns.get(thread_id)
        if st is None:
            return False
        st.cancel_event.set()
        rt = st.runtime
        if rt is not None:
            try:
                rt.abort()
            except Exception:
                pass
        self.event_bus.publish(
            "turn_status",
            {
                "thread_id": thread_id,
                "msg_id": st.msg_id,
                "status_message": "Stopping…",
            },
        )
        return True
