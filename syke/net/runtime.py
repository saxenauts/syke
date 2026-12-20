"""Daemon-embedded symmetric SykeNetRuntime (dormant when unpaired, live push when paired)."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

from syke.net.devices import (
    active_peer_pubkeys,
    load_devices_state,
    load_or_create_device_identity,
)
from syke.net.keys import load_network_config
from syke.net.outbox import NetOutboxDB
from syke.net.peer_state import PeerStateDB
from syke.net.protocol import ValidatedEnvelope, build_a2a_task_result
from syke.net.relay_ws import RelayClient, submit_nostr_coro
from syke.net.sync import (
    apply_owner_control_events,
    execute_remote_ask_job,
    process_gift_wrap_batch,
    queue_envelope_to_peers,
    sync_once,
)

log = logging.getLogger(__name__)

HEARTBEAT_INTERVAL_S = 5.0
SLEEP_WAKE_DRIFT_THRESHOLD_S = 15.0
RECONNECT_BACKOFF_MIN_S = 2.0
RECONNECT_BACKOFF_MAX_S = 60.0
MAX_CONCURRENT_REMOTE_ASKS = 2


class SykeNetRuntime:
    """Single background asyncio runtime embedded inside SykeDaemon.

    Guarantees:
      - Dormant (0 sockets, 0 bytes) when unpaired and outbox is empty.
      - Single persistent NIP-42 push WebSocket when paired.
      - 5s wall-vs-monotonic clock drift detector triggers immediate wake catch-up.
      - Non-blocking ThreadPoolExecutor for slow remote asks (pings/revokes stay <1s).
      - Immediate UDS IPC `poke()` wakeup whenever local CLI queues outbox items.
    """

    def __init__(
        self,
        *,
        user_id: str,
        home: Path | None = None,
        relay_urls_override: list[str] | None = None,
    ) -> None:
        self.user_id = user_id
        self.home = home
        self.relay_urls_override = relay_urls_override
        self._stop_event = threading.Event()
        self._future: Future[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._poke_event: asyncio.Event | None = None
        self._pending_poke = False
        self._ask_pool = ThreadPoolExecutor(
            max_workers=MAX_CONCURRENT_REMOTE_ASKS,
            thread_name_prefix="syke-remote-ask",
        )
        self._refresh_pool = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="syke-page-refresh",
        )
        self._page_refresh_lock = threading.Lock()
        self._lock = threading.Lock()
        self._orphans_recovered = False
        self._state: dict[str, Any] = {
            "running": False,
            "mode": "dormant",
            "connected": False,
            "last_sync_at": None,
            "last_wake_at": None,
            "last_error": None,
            "reconnects": 0,
        }

    def start(self) -> None:
        ready: threading.Event | None = None
        with self._lock:
            if self._future is not None and not self._future.done():
                return
            self._stop_event.clear()
            self._pending_poke = False
            self._state["running"] = True
            ready = threading.Event()

            async def _runner() -> None:
                loop = asyncio.get_running_loop()
                poke_ev = asyncio.Event()
                with self._lock:
                    self._loop = loop
                    self._poke_event = poke_ev
                    if self._pending_poke or self._stop_event.is_set():
                        poke_ev.set()
                        self._pending_poke = False
                ready.set()
                try:
                    await self._main_loop()
                except asyncio.CancelledError:
                    pass
                except Exception as exc:
                    log.error("SykeNetRuntime crashed: %s", exc, exc_info=True)
                    self._set_state(last_error=str(exc), connected=False)
                finally:
                    with self._lock:
                        self._loop = None
                        self._poke_event = None

            self._future = submit_nostr_coro(_runner())
        if ready is not None:
            ready.wait(timeout=5.0)

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            loop = self._loop
            poke = self._poke_event
            fut = self._future
        if loop is not None and poke is not None and loop.is_running():
            try:
                loop.call_soon_threadsafe(poke.set)
            except RuntimeError:
                pass
        if fut is not None:
            try:
                fut.result(timeout=5.0)
            except TimeoutError:
                fut.cancel()
                try:
                    fut.result(timeout=2.0)
                except Exception:
                    pass
            except Exception:
                pass
        self._ask_pool.shutdown(wait=False, cancel_futures=True)
        self._refresh_pool.shutdown(wait=False, cancel_futures=True)
        with self._lock:
            self._future = None
            self._loop = None
            self._poke_event = None
            self._pending_poke = False
            self._state["running"] = False
            self._state["connected"] = False
            self._state["mode"] = "stopped"

    def poke(self) -> None:
        """Wake the network runtime immediately (e.g. after CLI queues an envelope or pairs)."""
        with self._lock:
            loop = self._loop
            poke = self._poke_event
            if loop is None or poke is None or not loop.is_running():
                self._pending_poke = True
                return
        try:
            loop.call_soon_threadsafe(poke.set)
        except RuntimeError:
            pass

    def status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def _set_state(self, **updates: Any) -> None:
        with self._lock:
            self._state.update(updates)

    def _should_be_active(self) -> tuple[bool, dict[str, Any]]:
        if os.environ.get("SYKE_NET_DISABLED") == "1":
            return False, {}
        state = load_devices_state(home=self.home)
        owner_pk = str(state.get("owner_pubkey") or "")
        if not owner_pk:
            return False, state
        peers = active_peer_pubkeys(state)
        if peers:
            return True, state
        # Also stay briefly active if pending outbox (e.g. final revocation broadcast) exists
        if NetOutboxDB(home=self.home).pending_outbox():
            return True, state
        return False, state

    def _submit_remote_ask(self, validated: ValidatedEnvelope) -> None:
        """Dispatch a remote task/request off the WebSocket event loop into the worker pool."""
        self._ask_pool.submit(
            execute_remote_ask_job,
            validated,
            home=self.home,
            user_id=self.user_id,
            on_outbox_ready=self.poke,
        )

    def _extract_active_projects(self) -> list[str]:
        """Extract up to 8 short project/section labels from local MEMEX.md (zero raw prose)."""
        base = (self.home or Path.home()).expanduser().resolve()
        memex_path = base / ".syke" / "workspace" / "MEMEX.md"
        if not memex_path.is_file():
            return []
        try:
            text = memex_path.read_text(encoding="utf-8")[:8000]
        except OSError:
            return []

        local_spaces = _load_local_only_spaces(home=self.home)
        local_subs, local_pats = _compile_local_only_matchers(local_spaces)

        projects: list[str] = []
        seen: set[str] = set()
        for line in text.splitlines():
            s = line.strip()
            if s.startswith("- **") and "**" in s[4:]:
                label = s[4 : s.index("**", 4)].strip()
                label = re.sub(r"\s*\([^)]*\)\s*", "", label).strip(" :-—")
            elif s.startswith("## "):
                label = s[3:].strip()
            else:
                continue
            if not label or len(label) > 36:
                continue
            if _text_references_local_only_space(label, local_subs, local_pats) or (
                _text_references_local_only_space(s, local_subs, local_pats)
            ):
                continue
            key = label.lower()
            if key in {"person", "agents", "now", "recent"} or key in seen:
                continue
            seen.add(key)
            projects.append(label)
            if len(projects) >= 8:
                break
        return projects

    def _queue_local_peer_card(self) -> None:
        state = load_devices_state(home=self.home)
        if not active_peer_pubkeys(state):
            return
        dev = load_or_create_device_identity(home=self.home)
        this_dev = state.get("this_device") or {}
        seq = PeerStateDB(home=self.home).next_local_card_seq()
        queue_envelope_to_peers(
            msg_type="peer/card",
            payload={
                "name": str(this_dev.get("name") or dev.device_name),
                "os": str(this_dev.get("os") or dev.os_name),
                "origin_seq": seq,
                "active_projects": self._extract_active_projects(),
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
            ttl_s=7 * 86400,
            priority=40,
            home=self.home,
        )

    def _maybe_refresh_saved_pages(self) -> None:
        """Quietly re-sync already-tracked saved HTML pages if edited on disk (non-overlapping)."""
        if not self._page_refresh_lock.acquire(blocking=False):
            return
        try:
            from syke.cli_commands.page import refresh_modified_saved_pages

            refreshed = refresh_modified_saved_pages(home=self.home, debounce_s=10.0)
            if refreshed > 0:
                log.info("Auto-refreshed %d modified saved page(s)", refreshed)
                self.poke()
        except Exception as exc:
            log.debug("Saved page auto-refresh skipped: %s", exc)
        finally:
            self._page_refresh_lock.release()

    async def _sleep_or_poke(self, seconds: float) -> bool:
        """Wait up to `seconds`, returning early if stopped or poked. Returns True if poked."""
        assert self._poke_event is not None
        if self._stop_event.is_set():
            return False
        try:
            await asyncio.wait_for(self._poke_event.wait(), timeout=seconds)
            self._poke_event.clear()
            return True
        except TimeoutError:
            return False

    async def _main_loop(self) -> None:
        backoff = RECONNECT_BACKOFF_MIN_S
        while not self._stop_event.is_set():
            active, state = self._should_be_active()
            if not active:
                self._set_state(mode="dormant", connected=False)
                await self._sleep_or_poke(HEARTBEAT_INTERVAL_S)
                continue

            self._set_state(mode="active")
            try:
                await self._run_connected_session(state)
                backoff = RECONNECT_BACKOFF_MIN_S
            except Exception as exc:
                self._set_state(
                    connected=False,
                    last_error=str(exc),
                    reconnects=int(self.status().get("reconnects", 0)) + 1,
                )
                log.warning("SykeNetRuntime session error (retry in %.0fs): %s", backoff, exc)
                await self._sleep_or_poke(backoff)
                backoff = min(RECONNECT_BACKOFF_MAX_S, backoff * 2.0)

    def _recover_orphaned_remote_asks(self) -> int:
        """Fail & notify any inbound asks interrupted by a previous daemon restart."""
        if self._orphans_recovered:
            return 0
        self._orphans_recovered = True
        try:
            outbox = NetOutboxDB(home=self.home)
            orphans = outbox.recover_orphaned_inbound_jobs()
            if not orphans:
                return 0
            state = load_devices_state(home=self.home)
            dev = load_or_create_device_identity(home=self.home)
            machine_name = str((state.get("this_device") or {}).get("name") or dev.device_name)
            notified = 0
            for job in orphans:
                sender_pk = str(job.get("sender_pubkey") or "").strip().lower()
                task_id = str(job.get("job_id") or "").strip()
                if not sender_pk or not task_id:
                    continue
                queue_envelope_to_peers(
                    msg_type="task/result",
                    payload=build_a2a_task_result(
                        task_id=task_id,
                        ok=False,
                        error=(
                            f"Interrupted by a Syke restart on {machine_name} "
                            "— tap Retry to ask again."
                        ),
                        machine=machine_name,
                    ),
                    target_pubkeys=[sender_pk],
                    ttl_s=3600,
                    priority=20,
                    home=self.home,
                )
                notified += 1
            if notified:
                log.info("Recovered %d orphaned inbound remote ask(s) on startup", notified)
            return notified
        except Exception as exc:
            log.debug("Orphan remote ask recovery skipped: %s", exc)
            return 0

    async def _run_connected_session(self, state: dict[str, Any]) -> None:
        owner_pk = str(state.get("owner_pubkey") or "")
        dev = load_or_create_device_identity(home=self.home)
        cfg = load_network_config(home=self.home)
        relays = self.relay_urls_override or cfg.ws_relays
        outbox = NetOutboxDB(home=self.home)

        # 0. Fail & notify any inbound asks stranded by a prior daemon restart
        self._recover_orphaned_remote_asks()

        # 1. Queue fresh presence card and run full Pass-0/Pass-1 catch-up first
        self._queue_local_peer_card()
        rep = await sync_once(
            home=self.home,
            relay_urls_override=relays,
            user_id=self.user_id,
            handle_remote_asks=True,
            ask_executor=self._submit_remote_ask,
        )
        self._set_state(
            connected=True,
            last_sync_at=int(time.time()),
            last_error=rep.errors[-1] if rep.errors else None,
        )

        # 2. Hold a single persistent NIP-42 push WebSocket for <1s live events + wake detection
        last_wall = time.time()
        last_mono = time.monotonic()
        last_page_check = last_mono
        last_cursor_raw = outbox.get_meta("last_sync_ts", "0")
        since_ts = int(last_cursor_raw) if last_cursor_raw.isdigit() else 0

        async with RelayClient(dev.keys, relays) as rc:
            notifs = await rc.subscribe_inbox(
                device_pubkey_hex=dev.pubkey_hex,
                owner_pubkey_hex=owner_pk,
                since_ts=since_ts if since_ts > 0 else None,
            )
            self._set_state(connected=True)

            while not self._stop_event.is_set():
                # Check if pairing was removed/revoked locally
                still_active, _ = self._should_be_active()
                if not still_active:
                    return

                # Sleep/wake clock-drift detection (monotonic clock pauses during system sleep)
                now_wall = time.time()
                now_mono = time.monotonic()
                drift = abs((now_wall - last_wall) - (now_mono - last_mono))
                last_wall, last_mono = now_wall, now_mono
                if drift > SLEEP_WAKE_DRIFT_THRESHOLD_S:
                    log.info(
                        "System sleep/wake detected (clock drift=%.1fs); reconnecting for catch-up",
                        drift,
                    )
                    self._set_state(last_wake_at=int(now_wall), connected=False)
                    return

                # Debounced check for edited tracked pins.json pages (every 20s, dedicated worker)
                if (now_mono - last_page_check) >= 20.0:
                    last_page_check = now_mono
                    if not self._page_refresh_lock.locked():
                        self._refresh_pool.submit(self._maybe_refresh_saved_pages)

                # Drain any newly queued outbound envelopes (e.g. ask replies, pins, pokes)
                assert self._poke_event is not None
                if self._poke_event.is_set():
                    self._poke_event.clear()
                pending = outbox.pending_outbox()
                if pending:
                    from syke.net.sync import SyncReport, _drain_outbox_with_client

                    drain_rep = SyncReport()
                    await _drain_outbox_with_client(rc, outbox, drain_rep)
                    if drain_rep.outbox_sent:
                        self._set_state(last_sync_at=int(time.time()))

                # Race live relay event vs short heartbeat/poke wake
                evt = await self._next_event_or_poke(rc, notifs, timeout_s=HEARTBEAT_INTERVAL_S)
                if evt is None:
                    continue

                if evt.kind().as_u16() == 30078:
                    apply_owner_control_events([evt], owner_pubkey_hex=owner_pk, home=self.home)
                elif evt.kind().as_u16() == 1059:
                    process_gift_wrap_batch(
                        [evt],
                        home=self.home,
                        user_id=self.user_id,
                        handle_remote_asks=True,
                        ask_executor=self._submit_remote_ask,
                        on_outbox_ready=self.poke,
                    )
                    outbox.set_meta("last_sync_ts", str(int(time.time())))
                    self._set_state(last_sync_at=int(time.time()))

    async def _next_event_or_poke(self, rc: RelayClient, notifs, *, timeout_s: float):
        assert self._poke_event is not None
        evt_task = asyncio.create_task(rc.next_event(notifs, timeout_s=timeout_s))
        poke_task = asyncio.create_task(self._poke_event.wait())
        try:
            done, pending = await asyncio.wait(
                {evt_task, poke_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for p in pending:
                p.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            if evt_task in done:
                return evt_task.result()
            return None
        finally:
            for t in (evt_task, poke_task):
                if not t.done():
                    t.cancel()


# --- Host-Gated Post-Synthesis Local-Only Peer Note Emission (Decision 2A & INV-1) ---


PEER_NOTE_RECENT_ROW_LIMIT = 10
PEER_NOTE_ITEM_CHAR_LIMIT = 175
PEER_NOTE_SUMMARY_CHAR_LIMIT = 1800

_GENERIC_ROOT_BASENAMES = frozenset(
    {"tmp", "temp", "var", "home", "users", "user", "root", "private", "opt", "etc", "srv"}
)


def _load_local_only_spaces(*, home: Path | None = None):
    from syke.spaces import SPACES_PATH, load_spaces

    if home is not None:
        return load_spaces(home=home).local_only_spaces()
    home_spaces = Path.home() / ".syke" / "spaces.json"
    if home_spaces.is_file():
        return load_spaces(home=Path.home()).local_only_spaces()
    if SPACES_PATH.is_file():
        return load_spaces(home=None).local_only_spaces()
    return []


def _compile_local_only_matchers(
    local_spaces,
) -> tuple[tuple[str, ...], tuple[re.Pattern[str], ...]]:
    substrings: list[str] = []
    patterns: list[re.Pattern[str]] = []
    seen_sub: set[str] = set()
    seen_term: set[str] = set()

    def _add_sub(raw: str) -> None:
        val = raw.strip().lower()
        if val and val not in seen_sub:
            seen_sub.add(val)
            substrings.append(val)

    def _add_term(raw: str) -> None:
        val = raw.strip().lower()
        if len(val) < 2 or val in seen_term:
            return
        seen_term.add(val)
        patterns.append(
            re.compile(r"(?<![a-z0-9])" + re.escape(val) + r"(?![a-z0-9])", re.IGNORECASE)
        )

    home_str = str(Path.home().expanduser().resolve()).lower()
    for sp in local_spaces:
        _add_term(sp.id)
        _add_term(sp.name)
        _add_sub(f"spaces/{sp.id}")
        _add_sub(f"spaces\\{sp.id}")
        for root in sp.roots:
            if not root or not root.strip():
                continue
            raw_norm = os.path.abspath(os.path.expanduser(root.strip()))
            real_norm = os.path.realpath(os.path.expanduser(root.strip()))
            for candidate in (root.strip(), raw_norm, real_norm):
                _add_sub(candidate)
                if candidate.lower().startswith(home_str + os.sep):
                    _add_sub("~" + candidate[len(home_str) :])
            basename = Path(real_norm).name.strip()
            if basename and basename.lower() not in _GENERIC_ROOT_BASENAMES:
                _add_term(basename)
    return tuple(substrings), tuple(patterns)


def _text_references_local_only_space(
    text: str,
    substrings: tuple[str, ...],
    patterns: tuple[re.Pattern[str], ...],
) -> bool:
    if not text or (not substrings and not patterns):
        return False
    lowered = text.lower()
    for sub in substrings:
        if sub in lowered:
            return True
    return any(pat.search(text) for pat in patterns)


def compute_local_evidence_watermark(
    db: Any,
    user_id: str,
    *,
    home: Path | None = None,
) -> tuple[str, str]:
    """Compute a strictly local-evidence watermark and compact first-party summary from syke.db.

    NEVER diffs MEMEX.md and NEVER reads ~/.syke/mesh/peers/ — strictly inspects local DB
    memory rows/timestamps authored on this machine, guaranteeing zero echo loops.
    Excludes any row referencing a ``local_only`` Space.
    Normalizes timestamps through SQLite ``datetime()`` so mixed ISO-8601 (``T``) and
    SQLite space-delimited timestamps always compare and sort chronologically.
    """
    conn = getattr(db, "conn", None)
    if conn is None:
        return "", ""
    try:
        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "memories" not in tables:
            return "", ""
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
        if "updated_at" in cols and "created_at" in cols:
            ts_expr = "COALESCE(NULLIF(updated_at, ''), created_at)"
        elif "updated_at" in cols:
            ts_expr = "updated_at"
        elif "created_at" in cols:
            ts_expr = "created_at"
        else:
            ts_expr = None
        text_col = (
            "content"
            if "content" in cols
            else ("summary" if "summary" in cols else ("text" if "text" in cols else None))
        )
        if not ts_expr or not text_col:
            return "", ""

        norm_ts = f"COALESCE(datetime({ts_expr}), {ts_expr})"
        has_id = "id" in cols
        has_space_id = "space_id" in cols
        order_clause = f"{norm_ts} DESC, id DESC" if has_id else f"{norm_ts} DESC, rowid DESC"

        count_row = conn.execute(f"SELECT COUNT(*), MAX({norm_ts}) FROM memories").fetchone()
        total_cnt = int(count_row[0] or 0) if count_row else 0
        max_ts = str(count_row[1] or "") if count_row else ""
        if total_cnt == 0 or not max_ts:
            return "", ""

        local_spaces = _load_local_only_spaces(home=home)
        local_space_ids = {sp.id for sp in local_spaces}
        local_subs, local_pats = _compile_local_only_matchers(local_spaces)

        id_col = "id" if has_id else "NULL"
        sp_col = "space_id" if has_space_id else "NULL"
        fetch_limit = PEER_NOTE_RECENT_ROW_LIMIT * 4 if local_spaces else PEER_NOTE_RECENT_ROW_LIMIT
        recent_rows = conn.execute(
            f"SELECT {id_col}, {text_col}, {sp_col}, {norm_ts} FROM memories "
            f"ORDER BY {order_clause} LIMIT {fetch_limit}"
        ).fetchall()

        snippets: list[str] = []
        top_id = ""
        filtered_max_ts = ""
        filtered_keys: list[str] = []
        for row in recent_rows:
            row_id = str(row[0] or "").strip()
            raw_text = " ".join(str(row[1] or "").split())
            row_space_id = str(row[2] or "").strip().lower()
            row_ts = str(row[3] or "").strip()
            if not raw_text:
                continue
            if local_spaces:
                if row_space_id and row_space_id in local_space_ids:
                    continue
                if _text_references_local_only_space(
                    row_id, local_subs, local_pats
                ) or _text_references_local_only_space(raw_text, local_subs, local_pats):
                    continue
            if not top_id and row_id:
                top_id = row_id
            if not filtered_max_ts and row_ts:
                filtered_max_ts = row_ts
            filtered_keys.append(f"{row_id}:{row_ts}")
            if (
                row_id
                and len(row_id) <= 64
                and any(ch.isalpha() for ch in row_id)
                and row_id.lower() not in raw_text[: len(row_id) + 8].lower()
            ):
                entry = f"{row_id}: {raw_text}"
            else:
                entry = raw_text
            if len(entry) > PEER_NOTE_ITEM_CHAR_LIMIT:
                entry = entry[: PEER_NOTE_ITEM_CHAR_LIMIT - 1].rstrip() + "…"
            snippets.append(entry)
            if len(snippets) >= PEER_NOTE_RECENT_ROW_LIMIT:
                break
        if not snippets:
            return "", ""

        parts: list[str] = []
        total_len = 0
        for item in snippets:
            sep_len = 2 if parts else 0
            if total_len + sep_len + len(item) > PEER_NOTE_SUMMARY_CHAR_LIMIT:
                remaining = PEER_NOTE_SUMMARY_CHAR_LIMIT - total_len - sep_len
                if remaining >= 40:
                    parts.append(item[: remaining - 1].rstrip() + "…")
                break
            parts.append(item)
            total_len += sep_len + len(item)
        summary = "; ".join(parts)
        if not summary:
            summary = snippets[0][:PEER_NOTE_SUMMARY_CHAR_LIMIT]

        if local_spaces:
            watermark_key = f"{user_id}|filtered|{'|'.join(filtered_keys)}|{filtered_max_ts}"
        else:
            watermark_key = (
                f"{user_id}|{total_cnt}|{max_ts}|{top_id}"
                if top_id
                else f"{user_id}|{total_cnt}|{max_ts}"
            )
        watermark = hashlib.sha256(watermark_key.encode()).hexdigest()[:24]
        return watermark, summary
    except Exception as exc:
        log.debug("Could not compute local evidence watermark: %s", exc)
        return "", ""


def emit_post_synthesis_peer_note(
    db: Any,
    user_id: str,
    synthesis_result: dict[str, Any],
    *,
    home: Path | None = None,
    runtime: SykeNetRuntime | None = None,
) -> bool:
    """Emit a host-gated anti-echo 1-hop `peer/note` after local synthesis with new evidence."""
    if synthesis_result.get("status") != "completed":
        return False
    state = load_devices_state(home=home)
    peers = active_peer_pubkeys(state)
    if not peers:
        return False

    try:
        watermark, summary = compute_local_evidence_watermark(db, user_id, home=home)
    except TypeError:
        watermark, summary = compute_local_evidence_watermark(db, user_id)
    if not watermark or not summary:
        return False

    # Defense-in-depth: scrub any segment referencing a local_only Space before queuing.
    local_spaces = _load_local_only_spaces(home=home)
    if local_spaces:
        local_subs, local_pats = _compile_local_only_matchers(local_spaces)
        kept_segments = [
            seg
            for seg in summary.split("; ")
            if seg.strip() and not _text_references_local_only_space(seg, local_subs, local_pats)
        ]
        summary = "; ".join(kept_segments).strip()
        if not summary:
            return False

    peer_state = PeerStateDB(home=home)
    allowed, reason = peer_state.should_emit_local_note(
        local_watermark=watermark,
        summary_text=summary,
        topic="synthesis",
    )
    if not allowed:
        log.debug("Skipped automatic peer/note emission (%s)", reason)
        return False

    dev = load_or_create_device_identity(home=home)
    queued = queue_envelope_to_peers(
        msg_type="peer/note",
        payload={
            "topic": "synthesis",
            "summary": summary,
            "origin_device": dev.pubkey_hex,
            "no_rebroadcast": True,
            "evidence_refs": [f"local-watermark:{watermark}"],
        },
        target_pubkeys=peers,
        ttl_s=14 * 86400,
        hop_count=1,
        priority=60,
        home=home,
    )
    if not queued:
        return False

    peer_state.mark_local_note_emitted(
        local_watermark=watermark,
        summary_text=summary,
        topic="synthesis",
    )
    if runtime is not None:
        runtime.poke()
    return True
