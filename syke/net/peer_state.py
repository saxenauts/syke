"""Partitioned peer memory store (~/.syke/network/peer_state.sqlite) and read-only mesh view.

Anti-Echo Invariant (INV-1):
  Incoming peer cards and peer notes NEVER enter control/records/ and NEVER mutate
  local syke.db. Each machine owns its own autonomous Syke brain. Incoming peer notes
  are stored strictly inside peer_state.sqlite and projected as read-only Markdown
  summaries under ~/.syke/mesh/peers/<peer>.md.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

DEFAULT_EMIT_COOLDOWN_S = 1800  # 30 minutes between automatic post-synthesis peer notes
PEER_AWAKE_WINDOW_S = 900  # <= 15 minutes since last_seen_at considered awake
PEER_RECENT_WINDOW_S = 3600  # <= 1 hour since last_seen_at considered recent
_SAFE_NAME_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_NON_ASKABLE_NAME_RE = re.compile(r"^(?:browser|iphone|ipad|android|phone)(?:\s+\d+)?$")
_NON_ASKABLE_OS_MARKERS = (
    "browser",
    "ipad",
    "iphone",
    "macintel",
    "ios",
    "android",
    "mobile",
    "phone",
    "pwa",
)


def read_paired_peers_readonly(
    *,
    home: Path | None = None,
    awake_window_s: int = PEER_AWAKE_WINDOW_S,
    recent_window_s: int = PEER_RECENT_WINDOW_S,
    askable_only: bool = True,
    now: int | None = None,
) -> list[dict[str, Any]]:
    """Read paired peers and awake/recent/asleep liveness without creating or mutating any files.

    Returns an empty list when unpaired, when only non-askable mobile/browser clients are
    paired (if ``askable_only=True``), or when ``~/.syke/network`` is unreadable.
    """
    try:
        base = (home or Path.home()).expanduser().resolve()
        net_dir = base / ".syke" / "network"
        devices_path = net_dir / "devices.json"
        if not devices_path.is_file():
            return []
        devices = json.loads(devices_path.read_text(encoding="utf-8"))
        if not isinstance(devices, dict):
            return []
    except (OSError, ValueError, TypeError):
        return []

    peers_raw = devices.get("peers")
    if not isinstance(peers_raw, dict) or not peers_raw:
        return []
    revoked_raw = devices.get("revoked")
    revoked = {str(k).lower() for k in revoked_raw} if isinstance(revoked_raw, dict) else set()

    cards: dict[str, dict[str, Any]] = {}
    peer_db = net_dir / "peer_state.sqlite"
    try:
        if peer_db.is_file():
            conn = sqlite3.connect(f"{peer_db.as_uri()}?mode=ro", uri=True, timeout=0.2)
            try:
                conn.row_factory = sqlite3.Row
                for row in conn.execute(
                    "SELECT peer_pubkey, peer_name, os_name, capabilities_json, last_seen_at "
                    "FROM peer_cards"
                ):
                    pk_lc = str(row["peer_pubkey"] or "").lower()
                    if not pk_lc:
                        continue
                    try:
                        caps = json.loads(row["capabilities_json"] or "{}")
                    except (ValueError, TypeError):
                        caps = {}
                    cards[pk_lc] = {
                        "peer_name": str(row["peer_name"] or ""),
                        "os_name": str(row["os_name"] or "unknown"),
                        "capabilities": caps if isinstance(caps, dict) else {},
                        "last_seen_at": int(row["last_seen_at"] or 0),
                    }
            finally:
                conn.close()
    except (OSError, sqlite3.Error, ValueError):
        cards = {}

    curr = int(now if now is not None else time.time())
    result: list[dict[str, Any]] = []
    for pk, info in peers_raw.items():
        pk_lc = str(pk).lower().strip()
        if not pk_lc or pk_lc in revoked or not isinstance(info, dict):
            continue
        card = cards.get(pk_lc, {})
        name = " ".join(
            str(info.get("name") or card.get("peer_name") or pk_lc[:12]).split()
        ).strip()[:64]
        os_name = str(info.get("os") or card.get("os_name") or "unknown")
        caps = card.get("capabilities") if isinstance(card.get("capabilities"), dict) else {}
        os_lc = os_name.lower()
        name_lc = name.lower()
        is_client_only = any(m in os_lc for m in _NON_ASKABLE_OS_MARKERS) or bool(
            _NON_ASKABLE_NAME_RE.match(name_lc)
        )
        can_ask = bool(caps.get("remote_ask", not is_client_only))
        if askable_only and not can_ask:
            continue
        last_seen_at = int(card.get("last_seen_at") or 0)
        if last_seen_at <= 0:
            liveness = "asleep"
        else:
            age = max(0, curr - last_seen_at)
            if age <= awake_window_s:
                liveness = "awake"
            elif age <= recent_window_s:
                liveness = "recent"
            else:
                liveness = "asleep"
        result.append(
            {
                "pubkey": pk_lc,
                "name": name,
                "os": os_name,
                "can_ask": can_ask,
                "last_seen_at": last_seen_at,
                "liveness": liveness,
            }
        )

    liveness_rank = {"awake": 0, "recent": 1, "asleep": 2}
    result.sort(key=lambda item: (liveness_rank.get(item["liveness"], 2), item["name"].lower()))
    return result


def _safe_peer_filename(name: str, fallback_pubkey: str) -> str:
    cleaned = _SAFE_NAME_RE.sub("-", name.strip()).strip("-.").lower()
    if not cleaned:
        cleaned = f"peer-{fallback_pubkey[:8].lower()}"
    return cleaned[:48]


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


def note_digest(summary: str, topic: str = "") -> str:
    normalized = " ".join(f"{topic.strip().lower()}|{summary.strip()}".split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


class PeerStateDB:
    """Stores peer capability cards, partitioned peer notes, and outbound anti-echo state."""

    def __init__(self, *, home: Path | None = None) -> None:
        base = (home or Path.home()).expanduser().resolve()
        self.home = base
        self.net_dir = base / ".syke" / "network"
        self.net_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.mesh_peers_dir = base / ".syke" / "mesh" / "peers"
        self.db_path = self.net_dir / "peer_state.sqlite"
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
                CREATE TABLE IF NOT EXISTS peer_cards (
                    peer_pubkey TEXT PRIMARY KEY,
                    peer_name TEXT NOT NULL,
                    os_name TEXT NOT NULL DEFAULT 'unknown',
                    origin_seq INTEGER NOT NULL DEFAULT 0,
                    capabilities_json TEXT NOT NULL DEFAULT '{}',
                    active_projects_json TEXT NOT NULL DEFAULT '[]',
                    last_seen_at INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS peer_notes (
                    id TEXT PRIMARY KEY,
                    peer_pubkey TEXT NOT NULL,
                    peer_name TEXT NOT NULL,
                    origin_device TEXT NOT NULL,
                    digest_sha256 TEXT NOT NULL,
                    topic TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL,
                    evidence_refs_json TEXT NOT NULL DEFAULT '[]',
                    created_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL DEFAULT 0,
                    received_at INTEGER NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_peer_notes_dedupe
                    ON peer_notes (peer_pubkey, digest_sha256);
                CREATE TABLE IF NOT EXISTS emit_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
        if sys.platform != "win32" and self.db_path.exists():
            os.chmod(self.db_path, 0o600)

    # --- Peer Capability Cards ---

    def upsert_peer_card(
        self,
        *,
        peer_pubkey: str,
        peer_name: str,
        os_name: str = "unknown",
        origin_seq: int = 0,
        capabilities: dict[str, Any] | None = None,
        active_projects: list[str] | None = None,
        last_seen_at: int | None = None,
    ) -> bool:
        """Monotonically update a peer's capability card; ignores stale origin_seq."""
        pk = peer_pubkey.lower().strip()
        now = int(time.time())
        seen_ts = int(last_seen_at if last_seen_at is not None else now)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT origin_seq FROM peer_cards WHERE peer_pubkey = ?", (pk,)
            ).fetchone()
            if row is not None and origin_seq > 0 and int(row["origin_seq"]) > origin_seq:
                return False
            conn.execute(
                """
                INSERT INTO peer_cards (
                    peer_pubkey, peer_name, os_name, origin_seq,
                    capabilities_json, active_projects_json, last_seen_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(peer_pubkey) DO UPDATE SET
                    peer_name = excluded.peer_name,
                    os_name = excluded.os_name,
                    origin_seq = MAX(peer_cards.origin_seq, excluded.origin_seq),
                    capabilities_json = excluded.capabilities_json,
                    active_projects_json = excluded.active_projects_json,
                    last_seen_at = MAX(peer_cards.last_seen_at, excluded.last_seen_at),
                    updated_at = excluded.updated_at
                """,
                (
                    pk,
                    peer_name,
                    os_name,
                    int(origin_seq),
                    json.dumps(capabilities or {}, separators=(",", ":")),
                    json.dumps(active_projects or [], separators=(",", ":")),
                    seen_ts,
                    now,
                ),
            )
        self._render_peer_markdown(pk)
        return True

    def touch_peer_seen(
        self, peer_pubkey: str, peer_name: str, *, os_name: str = "unknown"
    ) -> None:
        pk = peer_pubkey.lower().strip()
        now = int(time.time())
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO peer_cards (
                    peer_pubkey, peer_name, os_name, origin_seq,
                    capabilities_json, active_projects_json, last_seen_at, updated_at
                ) VALUES (?, ?, ?, 0, '{}', '[]', ?, ?)
                ON CONFLICT(peer_pubkey) DO UPDATE SET
                    peer_name = excluded.peer_name,
                    last_seen_at = MAX(peer_cards.last_seen_at, excluded.last_seen_at),
                    updated_at = excluded.updated_at
                """,
                (pk, peer_name, os_name, now, now),
            )

    def list_peer_cards(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM peer_cards ORDER BY updated_at DESC").fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["capabilities"] = json.loads(d.pop("capabilities_json", "{}") or "{}")
            except json.JSONDecodeError:
                d["capabilities"] = {}
            try:
                d["active_projects"] = json.loads(d.pop("active_projects_json", "[]") or "[]")
            except json.JSONDecodeError:
                d["active_projects"] = []
            out.append(d)
        return out

    # --- Partitioned Peer Notes (NEVER touches control/records/ or syke.db) ---

    def store_peer_note(
        self,
        *,
        note_id: str,
        peer_pubkey: str,
        peer_name: str,
        summary: str,
        topic: str = "",
        origin_device: str | None = None,
        evidence_refs: list[str] | None = None,
        created_at: int | None = None,
        expires_at: int = 0,
    ) -> bool:
        """Persist an incoming 1-hop peer note idempotently; returns True if newly inserted."""
        clean_summary = summary.strip()
        if not clean_summary:
            return False
        pk = peer_pubkey.lower().strip()
        origin = (origin_device or pk).lower().strip()
        if origin != pk:
            # Defense-in-depth against multi-hop rebroadcast
            return False
        clean_topic = topic.strip()
        is_snapshot = clean_topic.lower() in {"memex", "synthesis"}
        digest = note_digest(clean_summary, clean_topic)
        now = int(time.time())
        created = int(created_at if created_at is not None else now)

        with self._connect() as conn:
            if is_snapshot:
                existing = conn.execute(
                    "SELECT 1 FROM peer_notes WHERE peer_pubkey = ? AND digest_sha256 = ? LIMIT 1",
                    (pk, digest),
                ).fetchone()
                if existing is not None:
                    inserted = False
                else:
                    conn.execute(
                        """
                        DELETE FROM peer_notes
                        WHERE peer_pubkey = ? AND lower(topic) IN ('memex', 'synthesis')
                        """,
                        (pk,),
                    )
                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO peer_notes (
                            id, peer_pubkey, peer_name, origin_device, digest_sha256,
                            topic, summary, evidence_refs_json, created_at, expires_at, received_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            note_id,
                            pk,
                            peer_name,
                            origin,
                            digest,
                            clean_topic,
                            clean_summary,
                            json.dumps(evidence_refs or [], separators=(",", ":")),
                            created,
                            int(expires_at or 0),
                            now,
                        ),
                    )
                    inserted = cur.rowcount > 0
            else:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO peer_notes (
                        id, peer_pubkey, peer_name, origin_device, digest_sha256,
                        topic, summary, evidence_refs_json, created_at, expires_at, received_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        note_id,
                        pk,
                        peer_name,
                        origin,
                        digest,
                        clean_topic,
                        clean_summary,
                        json.dumps(evidence_refs or [], separators=(",", ":")),
                        created,
                        int(expires_at or 0),
                        now,
                    ),
                )
                inserted = cur.rowcount > 0
            # Keep peer_cards fresh too
            conn.execute(
                """
                INSERT INTO peer_cards (
                    peer_pubkey, peer_name, os_name, origin_seq,
                    capabilities_json, active_projects_json, last_seen_at, updated_at
                ) VALUES (?, ?, 'unknown', 0, '{}', '[]', ?, ?)
                ON CONFLICT(peer_pubkey) DO UPDATE SET
                    peer_name = excluded.peer_name,
                    last_seen_at = MAX(peer_cards.last_seen_at, excluded.last_seen_at),
                    updated_at = excluded.updated_at
                """,
                (pk, peer_name, now, now),
            )
        if inserted:
            self._render_peer_markdown(pk)
        return inserted

    def list_peer_notes(
        self,
        *,
        peer_pubkey: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        now = int(time.time())
        with self._connect() as conn:
            if peer_pubkey:
                rows = conn.execute(
                    """
                    SELECT * FROM peer_notes
                    WHERE peer_pubkey = ? AND (expires_at = 0 OR expires_at > ?)
                    ORDER BY created_at DESC LIMIT ?
                    """,
                    (peer_pubkey.lower().strip(), now, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM peer_notes
                    WHERE expires_at = 0 OR expires_at > ?
                    ORDER BY created_at DESC LIMIT ?
                    """,
                    (now, limit),
                ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["evidence_refs"] = json.loads(d.pop("evidence_refs_json", "[]") or "[]")
            except json.JSONDecodeError:
                d["evidence_refs"] = []
            out.append(d)
        return out

    def remove_peer(self, peer_pubkey: str) -> None:
        """Purge a revoked peer's cached notes and card projection."""
        pk = peer_pubkey.lower().strip()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT peer_name FROM peer_cards WHERE peer_pubkey = ?", (pk,)
            ).fetchone()
            conn.execute("DELETE FROM peer_cards WHERE peer_pubkey = ?", (pk,))
            conn.execute("DELETE FROM peer_notes WHERE peer_pubkey = ?", (pk,))
        if row is not None:
            fname = _safe_peer_filename(str(row["peer_name"]), pk) + ".md"
            (self.mesh_peers_dir / fname).unlink(missing_ok=True)
        self._render_index_markdown()

    # --- Host-Gated Outbound Anti-Echo Emission Guard ---

    def get_emit_meta(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM emit_state WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else default

    def set_emit_meta(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO emit_state (key, value) VALUES (?, ?)", (key, value)
            )

    def next_local_card_seq(self) -> int:
        raw = self.get_emit_meta("local_card_seq", "0")
        nxt = (int(raw) if raw.isdigit() else 0) + 1
        self.set_emit_meta("local_card_seq", str(nxt))
        return nxt

    def should_emit_local_note(
        self,
        *,
        local_watermark: str,
        summary_text: str,
        topic: str = "",
        cooldown_s: int = DEFAULT_EMIT_COOLDOWN_S,
        force: bool = False,
        now: int | None = None,
    ) -> tuple[bool, str]:
        """Host-gated anti-echo check before emitting an automatic post-synthesis peer/note.

        Returns ``(allowed, reason)``. Guarantees zero 2- or 3-machine echo loops because:
          1. Automatic emission requires a strictly new ``local_watermark`` (local evidence delta).
          2. Identical content digests are never re-emitted.
          3. Automatic emission enforces a cooldown (default 30m).
        """
        clean = summary_text.strip()
        if not clean:
            return False, "empty_summary"

        digest = note_digest(clean, topic)
        if not force:
            if not local_watermark:
                return False, "no_local_evidence_delta"
            last_wm = self.get_emit_meta("last_emitted_watermark", "")
            if local_watermark == last_wm:
                return False, "unchanged_local_watermark"
            last_digest = self.get_emit_meta("last_emitted_digest", "")
            if digest == last_digest:
                return False, "duplicate_digest"
            last_ts_raw = self.get_emit_meta("last_emitted_at", "0")
            last_ts = int(last_ts_raw) if last_ts_raw.isdigit() else 0
            curr = int(now if now is not None else time.time())
            if last_ts > 0 and (curr - last_ts) < cooldown_s:
                return False, "cooldown_active"
        return True, "ok"

    def mark_local_note_emitted(
        self,
        *,
        local_watermark: str,
        summary_text: str,
        topic: str = "",
        now: int | None = None,
    ) -> None:
        curr = int(now if now is not None else time.time())
        if local_watermark:
            self.set_emit_meta("last_emitted_watermark", local_watermark)
        self.set_emit_meta("last_emitted_digest", note_digest(summary_text, topic))
        self.set_emit_meta("last_emitted_at", str(curr))

    # --- Read-Only Markdown Projection (~/.syke/mesh/peers/<name>.md) ---

    def _render_peer_markdown(self, peer_pubkey: str) -> None:
        pk = peer_pubkey.lower().strip()
        now = int(time.time())
        with self._connect() as conn:
            card = conn.execute("SELECT * FROM peer_cards WHERE peer_pubkey = ?", (pk,)).fetchone()
            snapshot = conn.execute(
                """
                SELECT topic, summary, created_at FROM peer_notes
                WHERE peer_pubkey = ?
                  AND lower(topic) IN ('memex', 'synthesis')
                  AND (expires_at = 0 OR expires_at > ?)
                ORDER BY created_at DESC LIMIT 1
                """,
                (pk, now),
            ).fetchone()
            milestones = conn.execute(
                """
                SELECT topic, summary, created_at FROM peer_notes
                WHERE peer_pubkey = ?
                  AND lower(topic) NOT IN ('memex', 'synthesis')
                  AND (expires_at = 0 OR expires_at > ?)
                ORDER BY created_at DESC LIMIT 25
                """,
                (pk, now),
            ).fetchall()
        if card is None:
            return
        name = str(card["peer_name"])
        fname = _safe_peer_filename(name, pk) + ".md"
        projects = json.loads(card["active_projects_json"] or "[]")
        lines = [
            f"# Peer Syke: {name}",
            "",
            "> Read-only peer mirror (partitioned from local syke.db; never rebroadcast).",
            f"- Pubkey: `{pk[:16]}…`",
            f"- OS: `{card['os_name']}`",
            f"- Card seq: `{card['origin_seq']}`",
        ]
        if projects:
            lines.append(f"- Active projects: {', '.join(str(p) for p in projects[:12])}")
        lines.append("")
        if snapshot is not None:
            lines.append("## Peer MEMEX")
            lines.append("")
            lines.append(str(snapshot["summary"]).strip())
            lines.append("")
        if milestones:
            lines.append("## Shared Milestones")
            for n in milestones:
                topic_prefix = f"**[{n['topic']}]** " if n["topic"] else ""
                lines.append(f"- {topic_prefix}{n['summary']}")
            lines.append("")
        if snapshot is None and not milestones:
            lines.append("_No peer mirror or notes received yet._")
            lines.append("")
        _atomic_write_text(self.mesh_peers_dir / fname, "\n".join(lines), mode=0o600)
        self._render_index_markdown()

    def _render_index_markdown(self) -> None:
        cards = self.list_peer_cards()
        lines = [
            "# Known Peer Sykes (Read-Only Mesh View)",
            "",
            "> Autonomous paired peers. Query live via `syke ask --on <peer>`.",
            "",
        ]
        if not cards:
            lines.append("_No peer cards cached yet._")
        else:
            for c in cards:
                fname = _safe_peer_filename(str(c["peer_name"]), str(c["peer_pubkey"])) + ".md"
                lines.append(
                    f"- **{c['peer_name']}** ({c['os_name']}) — "
                    f"`{c['peer_pubkey'][:12]}…` -> `{fname}`"
                )
        lines.append("")
        _atomic_write_text(self.mesh_peers_dir / "INDEX.md", "\n".join(lines), mode=0o600)
