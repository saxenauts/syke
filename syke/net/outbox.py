"""Durable WAL SQLite outbox, replay caches, remote jobs, and synced cross-machine page cards."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

MAX_OUTBOX_ATTEMPTS = 12
SEEN_CACHE_MAX_AGE_S = 35 * 86400  # 35 days (exceeds 30d relay event retention)
MAX_REMOTE_JOB_PARTIAL_TEXT_CHARS = 16000


class NetOutboxDB:
    """Stores pending outbound envelopes, outer/inner replay caches, remote jobs, and page cards."""

    def __init__(self, *, home: Path | None = None) -> None:
        base = (home or Path.home()).expanduser().resolve()
        net_dir = base / ".syke" / "network"
        net_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db_path = net_dir / "outbox.sqlite"
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS outbox (
                    id TEXT PRIMARY KEY,
                    target_pubkey TEXT NOT NULL,
                    event_json TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    expires_at INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending',
                    last_error TEXT NOT NULL DEFAULT '',
                    priority INTEGER NOT NULL DEFAULT 50
                );
                CREATE TABLE IF NOT EXISTS seen_ids (
                    envelope_id TEXT PRIMARY KEY,
                    seen_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS seen_event_ids (
                    event_id TEXT PRIMARY KEY,
                    seen_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS remote_jobs (
                    job_id TEXT PRIMARY KEY,
                    sender_pubkey TEXT NOT NULL,
                    sender_name TEXT NOT NULL,
                    question TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    error TEXT NOT NULL DEFAULT '',
                    direction TEXT NOT NULL DEFAULT 'inbound',
                    target_pubkey TEXT NOT NULL DEFAULT '',
                    target_name TEXT NOT NULL DEFAULT '',
                    status_message TEXT NOT NULL DEFAULT '',
                    partial_text TEXT NOT NULL DEFAULT '',
                    partial_seq INTEGER NOT NULL DEFAULT 0,
                    answer TEXT NOT NULL DEFAULT '',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    expires_at INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS synced_cards (
                    card_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    source_machine TEXT NOT NULL,
                    source_ref TEXT NOT NULL,
                    sha256 TEXT,
                    relay_url TEXT,
                    key_b64url TEXT,
                    cached INTEGER NOT NULL DEFAULT 0,
                    expires_at INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL,
                    page_rev INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS sync_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            # Safe live migration for older outbox.sqlite databases
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(outbox)").fetchall()}
            migrations = [
                (
                    "expires_at",
                    "ALTER TABLE outbox ADD COLUMN expires_at INTEGER NOT NULL DEFAULT 0",
                ),
                (
                    "next_attempt_at",
                    "ALTER TABLE outbox ADD COLUMN next_attempt_at INTEGER NOT NULL DEFAULT 0",
                ),
                (
                    "status",
                    "ALTER TABLE outbox ADD COLUMN status TEXT NOT NULL DEFAULT 'pending'",
                ),
                (
                    "last_error",
                    "ALTER TABLE outbox ADD COLUMN last_error TEXT NOT NULL DEFAULT ''",
                ),
                (
                    "priority",
                    "ALTER TABLE outbox ADD COLUMN priority INTEGER NOT NULL DEFAULT 50",
                ),
            ]
            for col_name, ddl in migrations:
                if col_name not in cols:
                    conn.execute(ddl)
            job_cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(remote_jobs)").fetchall()
            }
            job_migrations = [
                (
                    "direction",
                    "ALTER TABLE remote_jobs ADD COLUMN direction TEXT NOT NULL DEFAULT 'inbound'",
                ),
                (
                    "target_pubkey",
                    "ALTER TABLE remote_jobs ADD COLUMN target_pubkey TEXT NOT NULL DEFAULT ''",
                ),
                (
                    "target_name",
                    "ALTER TABLE remote_jobs ADD COLUMN target_name TEXT NOT NULL DEFAULT ''",
                ),
                (
                    "status_message",
                    "ALTER TABLE remote_jobs ADD COLUMN status_message TEXT NOT NULL DEFAULT ''",
                ),
                (
                    "partial_text",
                    "ALTER TABLE remote_jobs ADD COLUMN partial_text TEXT NOT NULL DEFAULT ''",
                ),
                (
                    "partial_seq",
                    "ALTER TABLE remote_jobs ADD COLUMN partial_seq INTEGER NOT NULL DEFAULT 0",
                ),
                (
                    "answer",
                    "ALTER TABLE remote_jobs ADD COLUMN answer TEXT NOT NULL DEFAULT ''",
                ),
                (
                    "metadata_json",
                    "ALTER TABLE remote_jobs ADD COLUMN metadata_json TEXT NOT NULL DEFAULT '{}'",
                ),
                (
                    "expires_at",
                    "ALTER TABLE remote_jobs ADD COLUMN expires_at INTEGER NOT NULL DEFAULT 0",
                ),
            ]
            for col_name, ddl in job_migrations:
                if col_name not in job_cols:
                    conn.execute(ddl)
            card_cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(synced_cards)").fetchall()
            }
            if "page_rev" not in card_cols:
                conn.execute(
                    "ALTER TABLE synced_cards ADD COLUMN page_rev INTEGER NOT NULL DEFAULT 0"
                )
        if sys.platform != "win32" and self.db_path.exists():
            os.chmod(self.db_path, 0o600)

    def enqueue(
        self,
        envelope_id: str,
        target_pubkey: str,
        event_json: str,
        *,
        expires_at: int = 0,
        priority: int = 50,
    ) -> None:
        now = int(time.time())
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO outbox (
                    id, target_pubkey, event_json, created_at, attempts,
                    expires_at, next_attempt_at, status, last_error, priority
                ) VALUES (?, ?, ?, ?, 0, ?, 0, 'pending', '', ?)
                """,
                (envelope_id, target_pubkey, event_json, now, int(expires_at or 0), int(priority)),
            )

    def pending_outbox(
        self, *, limit: int = 100, include_backoff: bool = False
    ) -> list[dict[str, Any]]:
        now = int(time.time())
        with self._connect() as conn:
            # Auto-expire stale outbound envelopes so they never wedge the queue forever
            conn.execute(
                "UPDATE outbox SET status = 'expired' "
                "WHERE status = 'pending' AND expires_at > 0 AND expires_at < ?",
                (now,),
            )
            if include_backoff:
                rows = conn.execute(
                    """
                    SELECT id, target_pubkey, event_json, created_at, attempts,
                           expires_at, next_attempt_at, status, last_error, priority
                    FROM outbox
                    WHERE status = 'pending'
                    ORDER BY priority ASC, created_at ASC LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, target_pubkey, event_json, created_at, attempts,
                           expires_at, next_attempt_at, status, last_error, priority
                    FROM outbox
                    WHERE status = 'pending' AND next_attempt_at <= ?
                    ORDER BY priority ASC, created_at ASC LIMIT ?
                    """,
                    (now, limit),
                ).fetchall()
        return [dict(r) for r in rows]

    def mark_sent(self, envelope_id: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM outbox WHERE id = ?", (envelope_id,))

    def mark_dead_letter(self, envelope_id: str, error: str = "") -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE outbox SET status = 'dead_letter', last_error = ? WHERE id = ?",
                (error[:300], envelope_id),
            )

    def bump_attempt(
        self,
        envelope_id: str,
        *,
        error: str = "",
        max_attempts: int = MAX_OUTBOX_ATTEMPTS,
    ) -> None:
        now = int(time.time())
        with self._connect() as conn:
            row = conn.execute(
                "SELECT attempts, expires_at FROM outbox WHERE id = ?", (envelope_id,)
            ).fetchone()
            if row is None:
                return
            next_attempts = int(row["attempts"]) + 1
            expires_at = int(row["expires_at"] or 0)
            if next_attempts >= max_attempts or (expires_at > 0 and now >= expires_at):
                conn.execute(
                    "UPDATE outbox SET attempts = ?, status = 'dead_letter', "
                    "last_error = ? WHERE id = ?",
                    (next_attempts, error[:300], envelope_id),
                )
            else:
                delay_s = min(1800, 5 * (2 ** min(next_attempts, 8)))
                conn.execute(
                    """
                    UPDATE outbox
                    SET attempts = ?, next_attempt_at = ?, last_error = ?
                    WHERE id = ?
                    """,
                    (next_attempts, now + delay_s, error[:300], envelope_id),
                )

    # --- Replay Caches (outer Nostr event.id + inner envelope.id) ---

    def load_seen_ids(self) -> set[str]:
        with self._connect() as conn:
            rows = conn.execute("SELECT envelope_id FROM seen_ids").fetchall()
        return {str(r["envelope_id"]) for r in rows}

    def record_seen(self, envelope_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO seen_ids (envelope_id, seen_at) VALUES (?, ?)",
                (envelope_id, int(time.time())),
            )

    def is_event_seen(self, event_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM seen_event_ids WHERE event_id = ?", (event_id,)
            ).fetchone()
        return row is not None

    def load_seen_event_ids(self) -> set[str]:
        with self._connect() as conn:
            rows = conn.execute("SELECT event_id FROM seen_event_ids").fetchall()
        return {str(r["event_id"]) for r in rows}

    def record_seen_event(self, event_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO seen_event_ids (event_id, seen_at) VALUES (?, ?)",
                (event_id, int(time.time())),
            )

    def prune_seen_caches(self, *, max_age_s: int = SEEN_CACHE_MAX_AGE_S) -> int:
        cutoff = int(time.time()) - max(3600, int(max_age_s))
        with self._connect() as conn:
            c1 = conn.execute("DELETE FROM seen_ids WHERE seen_at < ?", (cutoff,)).rowcount
            c2 = conn.execute("DELETE FROM seen_event_ids WHERE seen_at < ?", (cutoff,)).rowcount
        return int(c1 + c2)

    # --- Remote Jobs (idempotent async task/request tracking) ---

    def claim_remote_job(
        self,
        *,
        job_id: str,
        sender_pubkey: str,
        sender_name: str,
        question: str,
    ) -> bool:
        """Atomically claim a remote ask job. Returns False if already claimed/running/done."""
        now = int(time.time())
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO remote_jobs (
                    job_id, sender_pubkey, sender_name, question, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'claimed', ?, ?)
                """,
                (job_id, sender_pubkey.lower(), sender_name, question, now, now),
            )
            return cur.rowcount > 0

    def update_remote_job(self, job_id: str, status: str, *, error: str = "") -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE remote_jobs SET status = ?, updated_at = ?, error = ? WHERE job_id = ?",
                (status, int(time.time()), error[:500], job_id),
            )

    def recover_orphaned_inbound_jobs(
        self,
        *,
        error: str = "Interrupted by daemon restart",
    ) -> list[dict[str, Any]]:
        """Mark stale in-flight inbound remote asks as failed after a daemon restart."""
        now = int(time.time())
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT job_id, sender_pubkey, sender_name, question, status, created_at
                FROM remote_jobs
                WHERE direction = 'inbound' AND status IN ('claimed', 'working')
                ORDER BY created_at ASC
                """
            ).fetchall()
            if not rows:
                return []
            ids = [str(r["job_id"]) for r in rows]
            conn.executemany(
                "UPDATE remote_jobs SET status = 'failed', updated_at = ?, error = ? "
                "WHERE job_id = ?",
                [(now, error[:500], jid) for jid in ids],
            )
        return [dict(r) for r in rows]

    @staticmethod
    def _format_remote_job_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        d = dict(row)
        try:
            d["metadata"] = json.loads(d.pop("metadata_json", "{}") or "{}")
        except json.JSONDecodeError:
            d["metadata"] = {}
        d["partial_text"] = str(d.get("partial_text") or "")
        d["partial_seq"] = int(d.get("partial_seq") or 0)
        return d

    def get_remote_job(self, job_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM remote_jobs WHERE job_id = ?", (job_id,)).fetchone()
        return self._format_remote_job_row(row)

    def create_outbound_job(
        self,
        *,
        job_id: str,
        target_pubkey: str,
        target_name: str,
        question: str,
        ttl_s: int = 3600,
    ) -> dict[str, Any]:
        now = int(time.time())
        expires_at = now + max(60, int(ttl_s))
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO remote_jobs (
                    job_id, sender_pubkey, sender_name, question, status,
                    created_at, updated_at, error, direction,
                    target_pubkey, target_name, status_message,
                    partial_text, partial_seq, answer,
                    metadata_json, expires_at
                ) VALUES (
                    ?, '', 'self', ?, 'queued', ?, ?, '', 'outbound', ?, ?, '', '', 0, '', '{}', ?
                )
                """,
                (job_id, question, now, now, target_pubkey.lower(), target_name, expires_at),
            )
        return self.get_remote_job(job_id) or {}

    def record_outbound_job_update(
        self,
        job_id: str,
        *,
        status: str = "working",
        status_message: str = "",
        sender_pubkey: str | None = None,
        partial_text: str | None = None,
        seq: int | None = None,
        offset: int | None = None,
        delta: str | None = None,
    ) -> dict[str, Any] | None:
        """Apply a monotonic, offset-safe streaming update to an outbound remote job.

        Returns the updated job dict (including ``partial_text`` and ``partial_seq``)
        when applied, or ``None`` if the job is missing, unauthorized, already terminal,
        or the incoming ``seq`` is stale (``seq <= existing_seq``).
        """
        in_seq: int | None = None
        if seq is not None and not isinstance(seq, bool):
            try:
                in_seq = int(seq)
            except (TypeError, ValueError):
                in_seq = None

        in_offset: int | None = None
        if offset is not None and not isinstance(offset, bool):
            try:
                cand_off = int(offset)
                if cand_off >= 0:
                    in_offset = cand_off
            except (TypeError, ValueError):
                in_offset = None

        in_delta = delta if isinstance(delta, str) and delta else ""
        in_partial = partial_text if isinstance(partial_text, str) else None

        with self._connect() as conn:
            if sender_pubkey is not None:
                row = conn.execute(
                    """
                    SELECT * FROM remote_jobs
                    WHERE job_id = ?
                      AND direction = 'outbound'
                      AND target_pubkey = ?
                      AND status NOT IN ('completed', 'failed', 'canceled')
                    """,
                    (job_id, sender_pubkey.strip().lower()),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT * FROM remote_jobs
                    WHERE job_id = ?
                      AND direction = 'outbound'
                      AND status NOT IN ('completed', 'failed', 'canceled')
                    """,
                    (job_id,),
                ).fetchone()

            if row is None:
                return None

            cur_text = str(row["partial_text"] or "")
            cur_seq = int(row["partial_seq"] or 0)
            cur_status_msg = str(row["status_message"] or "")

            # Strict monotonic sequence guard: stale or duplicate out-of-order events never rewind.
            if in_seq is not None and in_seq <= cur_seq:
                return None

            next_seq = in_seq if in_seq is not None else cur_seq
            next_text = cur_text

            if in_delta and in_offset is not None:
                if in_offset == len(cur_text):
                    next_text = (cur_text + in_delta)[:MAX_REMOTE_JOB_PARTIAL_TEXT_CHARS]
                elif (
                    in_offset < len(cur_text)
                    and in_offset + len(in_delta) > len(cur_text)
                    and cur_text[in_offset:] == in_delta[: len(cur_text) - in_offset]
                ):
                    next_text = (cur_text + in_delta[len(cur_text) - in_offset :])[
                        :MAX_REMOTE_JOB_PARTIAL_TEXT_CHARS
                    ]
                elif in_partial is not None and len(in_partial) >= len(cur_text):
                    # Gap or offset mismatch: fall back cleanly to the authoritative snapshot.
                    next_text = in_partial[:MAX_REMOTE_JOB_PARTIAL_TEXT_CHARS]
            elif in_partial is not None:
                if len(in_partial) >= len(cur_text) and (in_partial or not cur_text):
                    next_text = in_partial[:MAX_REMOTE_JOB_PARTIAL_TEXT_CHARS]
            elif in_delta:
                if in_seq is not None or cur_seq == 0:
                    next_text = (cur_text + in_delta)[:MAX_REMOTE_JOB_PARTIAL_TEXT_CHARS]

            next_status_msg = status_message[:400] if status_message else cur_status_msg
            now = int(time.time())
            conn.execute(
                """
                UPDATE remote_jobs
                SET status = ?, status_message = ?, partial_text = ?,
                    partial_seq = ?, updated_at = ?
                WHERE job_id = ?
                """,
                (status, next_status_msg, next_text, next_seq, now, job_id),
            )
            updated_row = conn.execute(
                "SELECT * FROM remote_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
        return self._format_remote_job_row(updated_row)

    def record_outbound_job_result(
        self,
        job_id: str,
        *,
        ok: bool,
        answer: str = "",
        error: str = "",
        metadata: dict[str, Any] | None = None,
        canceled: bool = False,
        sender_pubkey: str | None = None,
    ) -> bool:
        final_status = "canceled" if canceled else ("completed" if ok else "failed")
        with self._connect() as conn:
            if sender_pubkey is not None:
                cur = conn.execute(
                    """
                    UPDATE remote_jobs
                    SET status = ?, answer = ?, error = ?, metadata_json = ?, updated_at = ?
                    WHERE job_id = ?
                      AND direction = 'outbound'
                      AND target_pubkey = ?
                      AND status NOT IN ('completed', 'failed', 'canceled')
                    """,
                    (
                        final_status,
                        answer,
                        error[:1000],
                        json.dumps(metadata or {}, separators=(",", ":"), default=str),
                        int(time.time()),
                        job_id,
                        sender_pubkey.strip().lower(),
                    ),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE remote_jobs
                    SET status = ?, answer = ?, error = ?, metadata_json = ?, updated_at = ?
                    WHERE job_id = ?
                      AND direction = 'outbound'
                      AND status NOT IN ('completed', 'failed', 'canceled')
                    """,
                    (
                        final_status,
                        answer,
                        error[:1000],
                        json.dumps(metadata or {}, separators=(",", ":"), default=str),
                        int(time.time()),
                        job_id,
                    ),
                )
            return cur.rowcount > 0

    def list_remote_jobs(
        self,
        *,
        direction: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        now = int(time.time())
        with self._connect() as conn:
            conn.execute(
                "UPDATE remote_jobs SET status = 'expired' "
                "WHERE status IN ('queued', 'working') AND expires_at > 0 AND expires_at < ?",
                (now,),
            )
            if direction:
                rows = conn.execute(
                    "SELECT * FROM remote_jobs WHERE direction = ? "
                    "ORDER BY created_at DESC LIMIT ?",
                    (direction, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM remote_jobs ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            formatted = self._format_remote_job_row(r)
            if formatted is not None:
                out.append(formatted)
        return out

    # --- Synced Page Cards ---

    def upsert_card(self, card: dict[str, Any]) -> bool:
        card_id = str(card.get("card_id") or card.get("id") or "").strip()
        if not card_id:
            return False
        incoming_rev = int(card.get("page_rev") or 0)
        now = int(time.time())
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT page_rev FROM synced_cards WHERE card_id = ?", (card_id,)
            ).fetchone()
            if existing is not None:
                existing_rev = int(existing["page_rev"] or 0)
                if existing_rev > incoming_rev:
                    return False
            conn.execute(
                """
                INSERT OR REPLACE INTO synced_cards (
                    card_id, title, source_machine, source_ref, sha256,
                    relay_url, key_b64url, cached, expires_at, updated_at, page_rev
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    card_id,
                    str(card.get("title") or "Untitled"),
                    str(card.get("source_machine") or "unknown"),
                    str(card.get("source_ref") or ""),
                    card.get("sha256"),
                    card.get("relay_url"),
                    card.get("key_b64url"),
                    1 if card.get("cached") else 0,
                    int(card.get("expires_at") or 0),
                    now,
                    incoming_rev,
                ),
            )
        return True

    def delete_card(self, card_id_or_sha: str) -> int:
        needle = card_id_or_sha.strip()
        if not needle:
            return 0
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM synced_cards WHERE card_id = ? OR sha256 = ?",
                (needle, needle.lower()),
            )
            return int(cur.rowcount)

    def list_cards(self, *, include_keys: bool = False) -> list[dict[str, Any]]:
        now = int(time.time())
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM synced_cards WHERE expires_at = 0 OR expires_at > ? "
                "ORDER BY updated_at DESC",
                (now,),
            ).fetchall()
        out = [dict(r) for r in rows]
        if not include_keys:
            for item in out:
                item.pop("key_b64url", None)
        return out

    def get_meta(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM sync_meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO sync_meta (key, value) VALUES (?, ?)",
                (key, value),
            )

    def snapshot_counts(self) -> dict[str, int]:
        with self._connect() as conn:
            pending = conn.execute(
                "SELECT COUNT(*) FROM outbox WHERE status = 'pending'"
            ).fetchone()[0]
            dead = conn.execute(
                "SELECT COUNT(*) FROM outbox WHERE status = 'dead_letter'"
            ).fetchone()[0]
            seen = conn.execute("SELECT COUNT(*) FROM seen_ids").fetchone()[0]
            cards = conn.execute("SELECT COUNT(*) FROM synced_cards").fetchone()[0]
        return {
            "pending_outbox": int(pending),
            "dead_letter_outbox": int(dead),
            "seen_envelopes": int(seen),
            "synced_cards": int(cards),
        }
