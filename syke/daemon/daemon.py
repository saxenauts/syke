"""Background service daemon."""

from __future__ import annotations

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

import asyncio
import json
import logging
import os
import plistlib
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO, cast

from syke.config import DAEMON_INTERVAL

logger = logging.getLogger(__name__)

PIDFILE = Path(os.path.expanduser("~/.config/syke/daemon.pid"))
LOCKFILE = Path(os.path.expanduser("~/.config/syke/daemon.lock"))


_TAG_MAP: dict[str, str] = {
    "syke.runtime.workspace": "WKSP",
    "syke.runtime.prompt_context": "WKSP",
    "syke.runtime": "PI",
    "syke.llm.pi_client": "PI",
    "syke.llm.pi_runtime": "PI",
    "syke.llm.backends.pi_synthesis": "SYNTH",
    "syke.llm.backends.pi_ask": "ASK",
    "syke.metrics": "COST",
    "syke.daemon.metrics": "COST",
    "syke.observe": "OBS",
    "syke.distribution": "DIST",
    "syke.memory": "MEM",
    "syke.net": "NET",
    "syke.config": "CONF",
}
_TAG_PREFIXES = sorted(_TAG_MAP, key=len, reverse=True)


class DaemonFormatter(logging.Formatter):
    """Symmetric daemon log format: ``2026-04-03 00:52:08 UTC TAG   message``."""

    def format(self, record: logging.LogRecord) -> str:
        tag = getattr(record, "tag", None)
        if not tag:
            name = record.name
            for prefix in _TAG_PREFIXES:
                if name == prefix or name.startswith(prefix + "."):
                    tag = _TAG_MAP[prefix]
                    break
            else:
                tag = "LOG"
        ts = datetime.fromtimestamp(record.created, UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
        return f"{ts} {tag:<5} {record.getMessage()}"


LAUNCHD_LABEL = "com.syke.daemon"
PLIST_PATH = Path(os.path.expanduser("~/Library/LaunchAgents")) / f"{LAUNCHD_LABEL}.plist"
LOG_PATH = Path(os.path.expanduser("~/.config/syke/daemon.log"))
SYSTEMD_SERVICE_NAME = "syke-daemon.service"
SYSTEMD_UNIT_PATH = Path(os.path.expanduser("~/.config/systemd/user")) / SYSTEMD_SERVICE_NAME


def _resolve_machine_name(*, home: Path | None = None) -> str:
    """Resolve the human machine name from devices.json, falling back to clean hostname."""
    try:
        base = (home or Path.home()).expanduser().resolve()
        devices_path = base / ".syke" / "network" / "devices.json"
        if devices_path.is_file():
            data = json.loads(devices_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                this_dev = data.get("this_device")
                if isinstance(this_dev, dict):
                    name = str(this_dev.get("name") or "").strip()
                    if name and name.lower() != "local":
                        return name
    except (OSError, ValueError, TypeError):
        pass
    host = socket.gethostname().strip()
    if host.lower().endswith(".local"):
        host = host[:-6]
    host = host.split(".")[0].strip()
    return host or "syke-host"


class SykeDaemon:
    def __init__(self, user_id: str, interval: int | None = None):
        self.user_id = user_id
        self._explicit_interval = interval is not None
        self.interval = int(interval) if interval is not None else DAEMON_INTERVAL
        self._stop_event = threading.Event()
        self._db = None
        self._pi_runtime = None
        self._ipc_server = None
        self._ro_ipc_server = None
        self._scoped_ipc_registry = None
        self._web_server = None
        self._net_runtime = None
        self._ask_workers = None
        self._worker_manager = None
        self._thread_manager = None
        self._runtime_executor = None
        self._runtime_executor_lock = threading.Lock()
        self._remote_proposals_lock = threading.Lock()
        self._remote_proposals: dict[str, tuple[str, dict[str, Any]]] = {}
        self._proposal_result_cbs_lock = threading.Lock()
        self._proposal_result_cbs: dict[str, Callable[[dict[str, Any]], None]] = {}
        self._runtime_lock = threading.Lock()
        self._worker_push_lock = threading.Lock()
        self._worker_push_ts: dict[str, float] = {}
        self._lock_handle: TextIO | None = None

    def run(self) -> None:
        """Main daemon loop — blocks until signal."""
        # Install DaemonFormatter so every line in daemon.log (stdout captured
        # by the service manager) has the same explicit-UTC log format.
        syke_logger = logging.getLogger("syke")
        for h in syke_logger.handlers:
            if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler):
                h.setFormatter(DaemonFormatter())

        signal.signal(signal.SIGTERM, self._signal_handler)
        signal.signal(signal.SIGINT, self._signal_handler)
        try:
            self._lock_handle = _acquire_daemon_lock()
        except DaemonInstanceLocked:
            logger.info(
                "user=%s duplicate daemon instance blocked", self.user_id, extra={"tag": "START"}
            )
            return
        _write_pid()
        logger.info(
            "user=%s interval=%ss pid=%s",
            self.user_id,
            self.interval,
            os.getpid(),
            extra={"tag": "START"},
        )

        try:
            from syke.cli_support.context import get_db

            self._db = get_db(self.user_id)

            # Migrate any existing saved pins matching local_only Space roots before network sync starts.
            try:
                from syke.pages.store import migrate_local_only_pins

                migrated = migrate_local_only_pins()
                if migrated:
                    logger.info(
                        "migrated %d saved page pin(s) to local_only Space boundary",
                        migrated,
                        extra={"tag": "SPACES"},
                    )
            except Exception as exc:
                logger.debug("migrate_local_only_pins skipped: %s", exc)

            # Initialize shared ThreadManager + WorkerManager before net/web start.
            tm = self._ensure_thread_manager()
            wm = self._ensure_worker_manager()
            try:
                from syke.net.sync import (
                    set_remote_proposals_handler,
                    set_runtime_control_handlers,
                    set_thread_manager,
                    set_worker_manager,
                )

                set_thread_manager(tm)
                set_worker_manager(wm)
                set_runtime_control_handlers(
                    approve=lambda pid, *, api_key=None, oauth_code=None, on_result_cb=None: (
                        self.approve_runtime_proposal(
                            pid,
                            api_key=api_key,
                            oauth_code=oauth_code,
                            on_result_cb=on_result_cb,
                            allow_remote_proxy=False,
                        )
                    ),
                    reject=lambda pid: self.reject_runtime_proposal(
                        pid,
                        allow_remote_proxy=False,
                    ),
                    oauth_input=lambda pid, value: self.submit_runtime_oauth_input(
                        pid,
                        value,
                        allow_remote_proxy=False,
                    ),
                )
                set_remote_proposals_handler(self._on_remote_proposals)
            except Exception as exc:
                logger.debug("set_thread_manager/set_worker_manager skipped: %s", exc)

            # Start network + IPC servers BEFORE Pi runtime so scoped sandbox
            # tokens and the restricted RO socket are ready for the warm runtime.
            self._start_net_runtime()
            self._start_ipc_server()
            self._start_pi_runtime()
            self._start_web_server()

            while not self._stop_event.is_set():
                self._ensure_process_markers()
                started = time.monotonic()
                cycle_failed = False
                cycle_error = ""
                try:
                    self._daemon_cycle(self._db)
                except Exception as exc:
                    cycle_failed = True
                    cycle_error = str(exc)
                    logger.error("cycle failed: %s", exc, extra={"tag": "ERROR"})
                # The interval runs start to start, so a long wake doesn't push the next one back.
                from syke import config as syke_config

                effective_interval = (
                    self.interval
                    if self._explicit_interval
                    else int(getattr(syke_config, "DAEMON_INTERVAL", self.interval))
                )
                self.interval = effective_interval
                wait_seconds = (
                    _cycle_failure_wait_seconds(cycle_error, effective_interval)
                    if cycle_failed
                    else max(0.0, effective_interval - (time.monotonic() - started))
                )
                if self._stop_event.wait(wait_seconds):
                    break
        finally:
            self._stop_web_server()
            self._stop_ask_workers()
            self._stop_pi_runtime()
            self._stop_ipc_server()
            self._stop_net_runtime()
            try:
                from syke.net.sync import (
                    set_remote_proposals_handler,
                    set_runtime_control_handlers,
                    set_thread_manager,
                    set_worker_manager,
                )

                set_remote_proposals_handler(None)
                set_runtime_control_handlers(approve=None, reject=None, oauth_input=None)
                set_thread_manager(None)
                set_worker_manager(None)
            except Exception:
                pass
            if self._db is not None:
                self._db.close()
                self._db = None
            _unlink_pidfile()
            _release_daemon_lock(self._lock_handle)
            self._lock_handle = None
            logger.info("daemon stopped", extra={"tag": "STOP"})

    def stop(self) -> None:
        self._stop_event.set()

    def _daemon_cycle(self, db) -> None:
        self._health_check()
        synthesis_result = self._synthesize(db)
        self._distribute(db, synthesis_result)
        if synthesis_result.get("status") == "completed":
            try:
                from syke.config import user_control_dir
                from syke.runtime.budget import clear_provider_outage_alerts

                clear_provider_outage_alerts(user_control_dir(self.user_id))
            except Exception:
                logger.debug("Clearing provider outage alerts skipped", exc_info=True)
            from syke.onboarding import mark_first_synthesis_complete

            mark_first_synthesis_complete(self.user_id)
            try:
                from syke.net.runtime import emit_post_synthesis_peer_note

                emit_post_synthesis_peer_note(
                    db,
                    self.user_id,
                    synthesis_result,
                    runtime=self._net_runtime,
                )
            except Exception as exc:
                logger.debug("Post-synthesis peer note skipped: %s", exc, extra={"tag": "NET"})
            try:
                from syke.config import user_control_dir, user_workspace_dir
                from syke.runtime.wake_outbox import dispatch_wake_outbox

                outbox_report = dispatch_wake_outbox(
                    workspace_root=user_workspace_dir(self.user_id),
                    control_dir=user_control_dir(self.user_id),
                    machine_name=_resolve_machine_name(),
                    thread_manager=self._ensure_thread_manager(),
                    worker_manager=self._ensure_worker_manager(),
                    page_save_fn=self._handle_ipc_page_save,
                    push_thread_fn=self._push_thread_sync_to_remotes,
                )
                if outbox_report.get("dispatched"):
                    logger.info(
                        "wake outbox dispatched %d action(s)",
                        int(outbox_report["dispatched"]),
                        extra={"tag": "SYNTH"},
                    )
            except Exception as exc:
                logger.debug("Post-synthesis wake outbox skipped: %s", exc, extra={"tag": "SYNTH"})
        else:
            if synthesis_result.get("status") in {"failed", "blocked"}:
                try:
                    from syke.config import user_control_dir
                    from syke.runtime.budget import maybe_emit_provider_outage_alert

                    maybe_emit_provider_outage_alert(
                        error=str(synthesis_result.get("error") or ""),
                        control_dir=user_control_dir(self.user_id),
                        machine_name=_resolve_machine_name(),
                        provider=str(synthesis_result.get("provider") or "") or None,
                        model=str(synthesis_result.get("model") or "") or None,
                        thread_manager=self._ensure_thread_manager(),
                        push_thread_fn=self._push_thread_sync_to_remotes,
                    )
                except Exception:
                    logger.debug("Provider outage alert notification skipped", exc_info=True)
            try:
                from syke.config import user_workspace_dir
                from syke.runtime.wake_outbox import clear_uncommitted_wake_outbox

                cleared = clear_uncommitted_wake_outbox(user_workspace_dir(self.user_id))
                if cleared:
                    logger.info(
                        "cleared %d uncommitted wake outbox file(s) after %s cycle",
                        cleared,
                        synthesis_result.get("status", "failed"),
                        extra={"tag": "SYNTH"},
                    )
            except Exception:
                pass

    def _health_check(self) -> dict[str, object]:
        from syke.daemon.metrics import run_health_check

        health = run_health_check(self.user_id)
        if not health.get("healthy", False):
            logger.warning("degraded", extra={"tag": "HEALTH"})
        return health

    def _synthesize(self, db) -> dict[str, object]:
        from syke import config as syke_config
        from syke.llm.backends.pi_synthesis import pi_synthesize
        from syke.source_selection import get_selected_sources

        # Enforce provider-agnostic monthly spend cap before launching a wake.
        if float(getattr(syke_config, "MONTHLY_BUDGET_USD", 0.0) or 0.0) > 0.0:
            try:
                from syke.config import user_control_dir
                from syke.runtime.budget import (
                    budget_exceeded_message,
                    maybe_emit_budget_alert,
                    monthly_spend_status,
                )

                budget_status = monthly_spend_status()
                if budget_status.get("exceeded") and budget_status.get("enforced"):
                    try:
                        maybe_emit_budget_alert(
                            status=budget_status,
                            control_dir=user_control_dir(self.user_id),
                            machine_name=_resolve_machine_name(),
                            thread_manager=self._ensure_thread_manager(),
                            push_thread_fn=self._push_thread_sync_to_remotes,
                        )
                    except Exception:
                        logger.debug("Budget alert notification skipped", exc_info=True)
                    msg = budget_exceeded_message(budget_status)
                    logger.warning("%s", msg, extra={"tag": "SYNTH"})
                    return {
                        "status": "skipped",
                        "reason": "monthly_budget_reached",
                        "error": msg,
                        "budget": budget_status,
                    }
            except Exception as exc:
                logger.debug("Monthly budget check skipped: %s", exc, extra={"tag": "SYNTH"})

        SYNTHESIS_TIMEOUT = 600  # 10 minutes
        if not self._runtime_lock.acquire(timeout=SYNTHESIS_TIMEOUT):
            logger.error(
                "Synthesis lock held for >%ds — possible hang",
                SYNTHESIS_TIMEOUT,
                extra={"tag": "SYNTH"},
            )
            return {"status": "failed", "error": "synthesis timeout (lock contention)"}
        try:
            selected_sources = get_selected_sources(self.user_id)
            result = pi_synthesize(
                db,
                self.user_id,
                selected_sources=selected_sources,
            )
        finally:
            self._runtime_lock.release()
        status = result.get("status", "unknown")
        if status == "completed":
            logger.info("completed", extra={"tag": "SYNTH"})
        elif status == "skipped":
            logger.info("skipped", extra={"tag": "SYNTH"})
        elif status == "blocked":
            logger.warning("blocked: %s", result.get("error", "unknown"), extra={"tag": "SYNTH"})
        else:
            logger.error("failed: %s", result.get("error", "unknown"), extra={"tag": "SYNTH"})
        return result

    def _distribute(self, db, synthesis_result: dict[str, object]) -> None:
        from syke.distribution import refresh_distribution

        status = synthesis_result.get("status")
        if status == "failed":
            logger.info("skipped (synthesis failed)", extra={"tag": "DIST"})
            return
        if status == "blocked":
            logger.info("skipped (setup blocked)", extra={"tag": "DIST"})
            return

        memex_changed = bool(synthesis_result.get("memex_updated", False))
        result = refresh_distribution(db, self.user_id, memex_updated=memex_changed)
        if result.memex_path:
            logger.info("memex -> %s", result.memex_path, extra={"tag": "DIST"})
        if result.skill_paths:
            logger.info("skills -> %d", len(result.skill_paths), extra={"tag": "DIST"})

        for warning in result.warnings:
            logger.warning("distribution: %s", warning, extra={"tag": "WARN"})

    def _start_pi_runtime(self, *, prewarm_foreground: bool = True) -> None:
        """Start the canonical Pi runtime for daemon-driven synthesis."""
        try:
            from syke.runtime import start_pi_runtime
            from syke.runtime.workspace import SESSIONS_DIR, WORKSPACE_ROOT, initialize_workspace
            from syke.source_selection import get_selected_sources

            selected_sources = get_selected_sources(self.user_id)
            initialize_workspace(selected_sources=selected_sources)
            from syke.llm.pi_client import resolve_pi_model

            try:
                resolve_pi_model(None)
            except RuntimeError as exc:
                logger.warning("runtime waiting for setup: %s", exc, extra={"tag": "SETUP"})
                return

            self._pi_runtime = start_pi_runtime(
                workspace_dir=WORKSPACE_ROOT,
                session_dir=SESSIONS_DIR,
                user_id=self.user_id,
            )
            logger.info(
                "runtime started (pid=%s)",
                self._pi_runtime._process.pid if self._pi_runtime._process else "?",
                extra={"tag": "PI"},
            )

            if prewarm_foreground:
                # Prewarm one Foreground pool slot in the background so interactive chat
                # never competes with synthesis wakes or pays cold boot latency.
                def _bg_prewarm() -> None:
                    try:
                        from syke.daemon.ipc import ro_socket_path_for_user
                        from syke.llm.backends.pi_ask import _resolve_ask_thinking_level
                        from syke.runtime.pool import get_runtime_pools

                        get_runtime_pools().foreground.prewarm(
                            workspace_dir=WORKSPACE_ROOT,
                            session_dir=SESSIONS_DIR,
                            thinking_level=_resolve_ask_thinking_level(None),
                            daemon_socket_path=ro_socket_path_for_user(self.user_id),
                            user_id=self.user_id,
                        )
                    except Exception:
                        logger.debug("Foreground pool prewarm skipped", exc_info=True)

                threading.Thread(
                    target=_bg_prewarm,
                    name="syke-fg-prewarm",
                    daemon=True,
                ).start()
        except FileNotFoundError as e:
            logger.error("Pi binary not found: %s", e, extra={"tag": "ERROR"})
        except Exception as e:
            logger.error("Pi runtime failed to start: %s", e, extra={"tag": "ERROR"})

    def _stop_synthesis_runtime(self) -> None:
        """Stop ONLY the synthesis singleton Pi runtime (leaves pools & workers untouched)."""
        if self._pi_runtime is not None:
            try:
                from syke.runtime import stop_pi_runtime

                stop_pi_runtime()
                logger.info("runtime stopped", extra={"tag": "PI"})
            except Exception as e:
                logger.error("Pi runtime stop failed: %s", e, extra={"tag": "ERROR"})
            self._pi_runtime = None

    def _stop_pi_runtime(self, *, include_pools: bool = True) -> None:
        """Stop Pi runtime and (on daemon shutdown/config change) all warm pools & workers."""
        if include_pools:
            try:
                from syke.runtime.pool import stop_runtime_pools

                stop_runtime_pools()
            except Exception as e:
                logger.error("Pi runtime pools stop failed: %s", e, extra={"tag": "ERROR"})
            if self._worker_manager is not None:
                try:
                    self._worker_manager.stop_all()
                except Exception:
                    pass
        self._stop_synthesis_runtime()

    def _start_net_runtime(self) -> None:
        """Start the daemon-embedded SykeNetRuntime (dormant/0 bytes when unpaired)."""
        try:
            from syke.net.runtime import SykeNetRuntime

            runtime = SykeNetRuntime(user_id=self.user_id)
            runtime.start()
            self._net_runtime = runtime
            logger.info("network runtime started", extra={"tag": "NET"})
        except Exception as e:
            logger.error("network runtime failed to start: %s", e, extra={"tag": "ERROR"})
            self._net_runtime = None

    def _stop_net_runtime(self) -> None:
        if self._net_runtime is not None:
            try:
                self._net_runtime.stop()
                logger.info("network runtime stopped", extra={"tag": "NET"})
            except Exception as e:
                logger.error("network runtime stop failed: %s", e, extra={"tag": "ERROR"})
            self._net_runtime = None

    def _handle_ipc_net_poke(self) -> dict[str, object]:
        if self._net_runtime is None:
            return {"ok": False, "mode": "stopped"}
        self._net_runtime.poke()
        return {"ok": True, **self._net_runtime.status()}

    def _handle_ipc_peer_list(self) -> dict[str, object]:
        from syke.cli_commands.pair import _build_peers_list_payload

        return _build_peers_list_payload(user_id=self.user_id, allow_ipc_fallback=False)

    def _handle_ipc_peer_ping(
        self, peer_needle: str | None, timeout_s: float
    ) -> list[dict[str, object]]:
        from syke.net.ask_remote import ping_peers_live

        return ping_peers_live(
            peer_needle=peer_needle,
            user_id=self.user_id,
            timeout_s=min(max(0.5, float(timeout_s)), 15.0),
            allow_ipc_fallback=False,
        )

    def _handle_ipc_peer_ask(self, request: dict[str, object]) -> dict[str, object]:
        import inspect as _inspect

        from syke.net.ask_remote import send_remote_peer_ask

        peer_needle = str(request.get("peer_needle") or request.get("peer") or "").strip()
        question = str(request.get("question") or "").strip()
        if not peer_needle or not question:
            raise ValueError("peer_ask requires peer_needle and question")
        raw_wait = request.get("wait_s")
        if raw_wait is None:
            raw_wait = request.get("timeout")
        wait_s = 120.0 if raw_wait is None else min(max(0.0, float(cast(Any, raw_wait))), 180.0)
        raw_ack = request.get("ack_timeout_s")
        ack_timeout_s = 8.0 if raw_ack is None else min(max(0.0, float(cast(Any, raw_ack))), 30.0)
        queue_if_asleep = bool(request.get("queue_if_asleep", True))
        raw_ttl = request.get("ttl_s")
        ttl_s = 3600 if raw_ttl is None else min(max(60, int(cast(Any, raw_ttl))), 86400)
        raw_hop = request.get("hop_count")
        hop_count = 0 if raw_hop is None else max(0, int(cast(Any, raw_hop)))
        raw_visited = request.get("visited_pubkeys")
        visited = (
            [str(p).strip().lower() for p in raw_visited if str(p).strip()]
            if isinstance(raw_visited, list)
            else []
        )
        raw_conversation = request.get("conversation")
        conversation = raw_conversation if isinstance(raw_conversation, list) else None
        raw_page_context = request.get("page_context")
        page_context = raw_page_context if isinstance(raw_page_context, dict) else None
        raw_thinking = request.get("thinking_level")
        thinking_level = (
            raw_thinking.strip().lower()
            if isinstance(raw_thinking, str) and raw_thinking.strip()
            else None
        )
        raw_context_id = request.get("context_id") or request.get("thread_id")
        context_id = (
            raw_context_id.strip()
            if isinstance(raw_context_id, str) and raw_context_id.strip()
            else None
        )

        call_kwargs: dict[str, Any] = {
            "peer_needle": peer_needle,
            "question": question,
            "user_id": self.user_id,
            "wait_s": wait_s,
            "ack_timeout_s": ack_timeout_s,
            "queue_if_asleep": queue_if_asleep,
            "ttl_s": ttl_s,
            "hop_count_override": hop_count,
            "visited_pubkeys": visited,
            "allow_ipc_fallback": False,
        }
        if conversation is not None:
            call_kwargs["conversation"] = conversation
        if page_context is not None:
            call_kwargs["page_context"] = page_context
        if thinking_level is not None:
            call_kwargs["thinking_level"] = thinking_level
        if context_id is not None:
            try:
                sig = _inspect.signature(send_remote_peer_ask)
                if "context_id" in sig.parameters or any(
                    p.kind == _inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                ):
                    call_kwargs["context_id"] = context_id
            except (TypeError, ValueError):
                pass
        return send_remote_peer_ask(**call_kwargs)

    def _handle_ipc_peer_jobs(self, limit: int = 20) -> dict[str, Any]:
        from syke.net.outbox import NetOutboxDB

        clamped_limit = min(max(1, 20 if limit is None else int(limit)), 200)
        jobs = NetOutboxDB().list_remote_jobs(direction="outbound", limit=clamped_limit)
        return {"ok": True, "count": len(jobs), "jobs": jobs}

    def _handle_ipc_peer_job_get(self, request: dict[str, Any]) -> dict[str, Any]:
        from syke.net.ask_remote import wait_for_remote_job

        job_id = str(request.get("job_id") or "").strip()
        if not job_id:
            raise ValueError("peer_job_get requires job_id")
        raw_wait = request.get("wait_s")
        wait_s = 0.0 if raw_wait is None else min(max(0.0, float(raw_wait)), 180.0)
        return wait_for_remote_job(
            job_id,
            user_id=self.user_id,
            wait_s=wait_s,
        )

    def _ensure_scoped_registry(self):
        if self._scoped_ipc_registry is None:
            from syke.daemon.ipc import ScopedIpcRegistry

            self._scoped_ipc_registry = ScopedIpcRegistry()
        return self._scoped_ipc_registry

    def register_scoped_token(
        self,
        *,
        scopes: Iterable[str],
        hop_count: int = 0,
        visited_pubkeys: Iterable[str] = (),
        worker_depth: int = 0,
        remote_readonly: bool | None = None,
        allow_runtime_propose: bool = False,
        thread_id: str | None = None,
    ) -> str:
        """Issue and register a scoped IPC token for a sandboxed child run."""
        return self._ensure_scoped_registry().register(
            scopes=scopes,
            hop_count=hop_count,
            visited_pubkeys=visited_pubkeys,
            worker_depth=worker_depth,
            remote_readonly=remote_readonly,
            allow_runtime_propose=allow_runtime_propose,
            thread_id=thread_id,
        )

    def revoke_scoped_token(self, token: str | None) -> bool:
        """Revoke a previously registered scoped IPC token."""
        if self._scoped_ipc_registry is None:
            return False
        return self._scoped_ipc_registry.revoke(token)

    @contextmanager
    def scoped_ipc_token(
        self,
        *,
        scopes: Iterable[str],
        hop_count: int = 0,
        visited_pubkeys: Iterable[str] = (),
        worker_depth: int = 0,
        remote_readonly: bool | None = None,
        allow_runtime_propose: bool = False,
        thread_id: str | None = None,
    ) -> Iterator[str]:
        """Context manager binding a scoped IPC token for the duration of a sandboxed run."""
        token = self.register_scoped_token(
            scopes=scopes,
            hop_count=hop_count,
            visited_pubkeys=visited_pubkeys,
            worker_depth=worker_depth,
            remote_readonly=remote_readonly,
            allow_runtime_propose=allow_runtime_propose,
            thread_id=thread_id,
        )
        try:
            yield token
        finally:
            self.revoke_scoped_token(token)

    def _handle_ipc_peer_notes(self, peer_needle: str | None, limit: int = 20) -> dict[str, Any]:
        from syke.net.ask_remote import resolve_peer_target
        from syke.net.peer_state import PeerStateDB

        clamped_limit = min(max(1, 20 if limit is None else int(limit)), 200)
        peer_pk: str | None = None
        if peer_needle:
            target = resolve_peer_target(peer_needle, require_ask_capability=False)
            peer_pk = target.pubkey
        notes = PeerStateDB().list_peer_notes(peer_pubkey=peer_pk, limit=clamped_limit)
        return {"ok": True, "count": len(notes), "notes": notes}

    def _handle_ipc_peer_inspect(self, peer_needle: str) -> dict[str, Any]:
        from syke.net.ask_remote import resolve_peer_target
        from syke.net.devices import load_devices_state
        from syke.net.peer_state import PeerStateDB

        needle = peer_needle.strip()
        if not needle:
            raise ValueError("peer_inspect requires peer_needle")
        target = resolve_peer_target(needle, require_ask_capability=False)
        state = load_devices_state()
        info = (state.get("peers") or {}).get(target.pubkey) or {}
        ps = PeerStateDB()
        card = next((c for c in ps.list_peer_cards() if c["peer_pubkey"] == target.pubkey), {})
        notes = ps.list_peer_notes(peer_pubkey=target.pubkey, limit=10)
        return {
            "ok": True,
            "peer": {
                "name": target.name,
                "pubkey": target.pubkey,
                "os": target.os_name,
                "is_admin": bool(info.get("is_admin", False)),
                "can_ask": target.can_ask,
                "last_seen_at": target.last_seen_at or None,
                "capabilities": card.get("capabilities", {}),
                "recent_notes": notes,
                "invoke": {
                    **(
                        {"ask": f'syke ask --on {target.name} "<question>" --json'}
                        if target.can_ask
                        else {}
                    ),
                    "ping": f"syke peers ping {target.name} --json",
                    "notes": f"syke peers notes --from {target.name} --json",
                },
            },
        }

    def _handle_ipc_memex_peer(self, peer_needle: str) -> dict[str, Any]:
        from syke.net.ask_remote import resolve_peer_target
        from syke.net.peer_state import PeerStateDB

        needle = peer_needle.strip()
        if not needle:
            raise ValueError("memex_peer requires peer_needle")
        target = resolve_peer_target(needle, require_ask_capability=False)
        ps = PeerStateDB()
        cards = {c["peer_pubkey"]: c for c in ps.list_peer_cards()}
        card = cards.get(target.pubkey) or {}
        notes = ps.list_peer_notes(peer_pubkey=target.pubkey, limit=25)
        return {
            "ok": True,
            "peer": {
                "name": target.name,
                "pubkey": target.pubkey,
                "os": target.os_name,
                "last_seen_at": card.get("last_seen_at") or target.last_seen_at,
                "active_projects": card.get("active_projects") or [],
                "capabilities": card.get("capabilities") or {},
            },
            "notes": [
                {
                    "id": n.get("id"),
                    "topic": n.get("topic") or "",
                    "summary": n.get("summary") or "",
                    "created_at": n.get("created_at") or 0,
                }
                for n in notes
            ],
            "next_actions": [
                f'syke ask --on {target.name} "<question>" --json',
                f"syke peers ping {target.name} --json",
            ],
        }

    def _handle_ipc_status_snapshot(self) -> dict[str, Any]:
        from syke.cli_support.discovery import build_orientation_payload

        return build_orientation_payload(
            self.user_id,
            write_cache=False,
            allow_ipc_fallback=False,
        )

    def _handle_ipc_page_save(self, request: dict[str, Any]) -> dict[str, Any]:
        if request.get("direct_key") or request.get("public") or request.get("share"):
            raise PermissionError("page_save over daemon IPC allows key-free #page=<id> links only")
        raw_path = str(request.get("path") or "").strip()
        if not raw_path:
            raise ValueError("page_save requires a file path")
        # Never call .resolve() before bundle_html_file() so symlinked entrypoints are caught.
        file_path = Path(os.path.abspath(os.path.expanduser(raw_path)))
        if file_path.is_symlink():
            raise PermissionError(f"Refusing symlinked HTML entrypoint: {file_path}")
        if not file_path.is_file():
            raise FileNotFoundError(f"HTML file not found: {file_path}")
        if bool(request.get("_restricted", False)):
            home_resolved = Path.home().expanduser().resolve()
            resolved_target = file_path.resolve(strict=True)
            if not resolved_target.is_relative_to(home_resolved):
                raise PermissionError(
                    f"Refusing page_save outside home directory over restricted IPC: {file_path}"
                )

        title_raw = request.get("title")
        title = str(title_raw).strip() if isinstance(title_raw, str) and title_raw.strip() else None
        ttl_days_raw = request.get("ttl_days")
        ttl_days = 30
        if ttl_days_raw is not None:
            ttl_days = max(1, min(90, int(ttl_days_raw)))
        ttl_s = max(3600, min(90 * 86400, ttl_days * 86400))
        no_fonts = bool(request.get("no_fonts", False))

        from hashlib import sha256 as _sha256

        from syke.config import WEB_ENABLED, WEB_PORT
        from syke.net.blossom import BlossomClient
        from syke.net.crypto import encrypt_html_blob
        from syke.net.keys import load_active_upload_identity, load_network_config
        from syke.net.relay_ws import run_async
        from syke.net.sync import drain_outbox_only, queue_envelope_to_peers
        from syke.pages.bundle import bundle_html_file
        from syke.pages.store import load_pins, upsert_pin, write_local_page_html
        from syke.spaces import has_symlink_component, load_spaces

        net_cfg = load_network_config()
        relay_url = net_cfg.relay_url.rstrip("/")
        bundled = bundle_html_file(
            file_path,
            title=title,
            inline_external_fonts=not no_fonts,
        )
        machine = socket.gethostname()
        now = int(time.time())
        existing = [p for p in load_pins() if p.get("source_path") == str(bundled.source_path)]
        prev_rev = int(existing[0].get("page_rev") or 0) if existing else 0
        page_rev = prev_rev + 1
        first_created_at = int(existing[0].get("created_at") or now) if existing else now
        try:
            source_mtime_ns = bundled.source_path.stat().st_mtime_ns
        except OSError:
            source_mtime_ns = 0

        spaces_reg = load_spaces()
        matched_space = spaces_reg.resolve_for_path(file_path) or spaces_reg.resolve_for_path(
            bundled.source_path
        )
        req_space = str(request.get("space_id") or "").strip().lower() or None
        if req_space and spaces_reg.is_local_only_space(req_space):
            req_space_local = True
        else:
            req_space_local = False
        existing_local_only = bool(existing and existing[0].get("local_only"))
        is_local_only = bool(
            bundled.local_only
            or existing_local_only
            or req_space_local
            or (matched_space is not None and matched_space.local_only)
        )
        if bool(request.get("_token_remote_readonly", False)) and is_local_only:
            raise PermissionError("Remote session cannot save pages from a local_only Space")
        effective_space_id = (
            bundled.space_id
            or (matched_space.id if matched_space is not None else None)
            or req_space
            or (str(existing[0].get("space_id") or "").strip() or None if existing else None)
        )
        if is_local_only and has_symlink_component(file_path):
            # Still allow saving strictly locally, never upload.
            pass

        if is_local_only:
            content_sha = _sha256(bundled.html.encode("utf-8")).hexdigest()
            page_id = str(existing[0].get("id") or "").strip() if existing else ""
            if not page_id:
                page_id = content_sha[:12]
            local_html_path = write_local_page_html(page_id, bundled.html)
            record = {
                "id": page_id,
                "page_rev": page_rev,
                "title": bundled.title,
                "source_path": str(bundled.source_path),
                "source_mtime_ns": source_mtime_ns,
                "source_machine": machine,
                "sha256": content_sha,
                "relay_url": "",
                "viewer_url": f"#page={page_id}",
                "plaintext_bytes": bundled.bundled_bytes,
                "ciphertext_bytes": 0,
                "inlined_local_assets": bundled.inlined_local_assets,
                "inlined_external_fonts": 0,
                "inline_external_fonts": False,
                "created_at": first_created_at,
                "updated_at": now,
                "expires_at": now + ttl_s,
                "local_only": True,
                "space_id": effective_space_id,
                "local_html_path": str(local_html_path),
            }
            upsert_pin(record, space_id=effective_space_id, local_only=True)
            local_url = f"http://127.0.0.1:{WEB_PORT}/#page={page_id}"
            return {
                "ok": True,
                "id": page_id,
                "page_rev": page_rev,
                "title": bundled.title,
                "source_path": str(bundled.source_path),
                "sha256": content_sha,
                "local_only": True,
                "space_id": effective_space_id,
                "local_html_path": str(local_html_path),
                "local_url": local_url,
                "page_url": local_url,
                "plaintext_bytes": bundled.bundled_bytes,
                "ciphertext_bytes": 0,
                "expires_at": now + ttl_s,
                "warnings": list(bundled.warnings),
            }

        identity = load_active_upload_identity()
        source_ref = f"{machine}://{bundled.source_path.name}"
        encrypted = encrypt_html_blob(
            bundled.html,
            title=bundled.title,
            source_ref=source_ref,
        )
        receipt = BlossomClient(relay_url).upload_blob(
            identity, encrypted.ciphertext, ttl_seconds=ttl_s
        )
        page_id = str(existing[0].get("id") or "").strip() if existing else ""
        if not page_id:
            page_id = receipt.sha256[:12]

        record = {
            "id": page_id,
            "page_rev": page_rev,
            "title": bundled.title,
            "source_path": str(bundled.source_path),
            "source_mtime_ns": source_mtime_ns,
            "source_machine": machine,
            "sha256": receipt.sha256,
            "relay_url": relay_url,
            "viewer_url": net_cfg.viewer_url,
            "plaintext_bytes": bundled.bundled_bytes,
            "ciphertext_bytes": receipt.size,
            "inlined_local_assets": bundled.inlined_local_assets,
            "inlined_external_fonts": bundled.inlined_external_fonts,
            "inline_external_fonts": not no_fonts,
            "created_at": first_created_at,
            "updated_at": now,
            "expires_at": now + ttl_s,
            "key_b64url": encrypted.key_b64url,
            "space_id": effective_space_id,
            "local_only": False,
        }
        upsert_pin(record, space_id=effective_space_id, local_only=False)

        queued_ids = queue_envelope_to_peers(
            msg_type="page/card",
            payload={
                "card_id": page_id,
                "page_rev": page_rev,
                "title": bundled.title,
                "source_machine": machine,
                "source_ref": source_ref,
                "sha256": receipt.sha256,
                "relay_url": relay_url,
                "key_b64url": encrypted.key_b64url,
                "cached": True,
                "expires_at": now + ttl_s,
            },
            ttl_s=ttl_s,
        )
        if queued_ids:
            if self._net_runtime is not None:
                self._net_runtime.poke()
            else:
                try:
                    run_async(asyncio.wait_for(drain_outbox_only(), timeout=6.0))
                except Exception:
                    pass

        page_url = f"{net_cfg.viewer_url.rstrip('/')}/#page={page_id}"
        result: dict[str, Any] = {
            "ok": True,
            "id": page_id,
            "page_rev": page_rev,
            "title": bundled.title,
            "source_path": str(bundled.source_path),
            "sha256": receipt.sha256,
            "relay_url": relay_url,
            "page_url": page_url,
            "plaintext_bytes": bundled.bundled_bytes,
            "ciphertext_bytes": receipt.size,
            "expires_at": now + ttl_s,
            "warnings": list(bundled.warnings),
        }
        if WEB_ENABLED:
            result["local_url"] = f"http://127.0.0.1:{WEB_PORT}/#page={page_id}"
        return result

    def _handle_ipc_page_list(self) -> dict[str, Any]:
        from syke.cli_commands.page import _unified_pages_list

        pages = _unified_pages_list(user_id=self.user_id, allow_ipc_fallback=False)
        return {"ok": True, "count": len(pages), "pages": pages}

    def _handle_ipc_page_remove(self, request: dict[str, Any]) -> dict[str, Any]:
        page_id = str(request.get("page_id") or "").strip()
        if not page_id:
            raise ValueError("page_remove requires page_id")
        delete_remote = bool(request.get("delete_remote", False))
        if bool(request.get("_restricted", False)) and delete_remote:
            raise PermissionError(
                "page_remove with delete_remote=True is forbidden on restricted daemon IPC socket"
            )

        from syke.net.blossom import BlossomClient, BlossomError
        from syke.net.keys import load_active_upload_identity, load_network_config
        from syke.net.outbox import NetOutboxDB
        from syke.net.relay_ws import run_async
        from syke.net.sync import drain_outbox_only, queue_envelope_to_peers
        from syke.pages.store import remove_pin

        outbox = NetOutboxDB()
        synced_match = next(
            (
                c
                for c in outbox.list_cards(include_keys=False)
                if c.get("card_id") == page_id or str(c.get("sha256", "")).startswith(page_id)
            ),
            None,
        )
        removed = remove_pin(page_id)
        deleted_synced = outbox.delete_card(page_id)
        if removed is None and deleted_synced == 0:
            raise ValueError(f"No saved page matching {page_id!r}")

        source_meta = removed or synced_match or {}
        sha = str(source_meta.get("sha256") or "")
        pid = str(source_meta.get("id") or source_meta.get("card_id") or page_id)
        title = str(source_meta.get("title") or page_id)
        is_local_only = bool(removed and removed.get("local_only"))

        remote_deleted = False
        remote_warning: str | None = None
        if delete_remote and sha and not is_local_only:
            identity = load_active_upload_identity()
            relay_url = str(source_meta.get("relay_url") or load_network_config().relay_url)
            try:
                BlossomClient(relay_url).delete_blob(identity, sha)
                remote_deleted = True
            except BlossomError as exc:
                remote_warning = str(exc)

        queued: list[str] = []
        if not is_local_only:
            queued = queue_envelope_to_peers(
                msg_type="page/delete",
                payload={"card_id": pid, "sha256": sha},
                ttl_s=7 * 86400,
            )
            if queued:
                if self._net_runtime is not None:
                    self._net_runtime.poke()
                else:
                    try:
                        run_async(asyncio.wait_for(drain_outbox_only(), timeout=5.0))
                    except Exception:
                        pass

        out: dict[str, Any] = {
            "ok": True,
            "id": pid,
            "title": title,
            "remote_deleted": remote_deleted,
            "peers_notified": len(queued),
        }
        if remote_warning:
            out["remote_warning"] = remote_warning
        return out

    def _handle_ipc_record_admit(self, request: dict[str, Any]) -> dict[str, Any]:
        from syke.config import user_control_dir
        from syke.control import admit_record
        from syke.spaces import load_spaces

        raw_text = request.get("text")
        if not isinstance(raw_text, str):
            raise ValueError("record_admit requires text")
        text = raw_text.strip()
        if not text:
            raise ValueError("record_admit requires non-empty text")
        if len(text.encode("utf-8")) > 64 * 1024:
            raise ValueError("record_admit text exceeds 64 KiB limit")
        share = bool(request.get("share", False))
        if bool(request.get("_restricted", False)) and share:
            raise PermissionError(
                "record_admit with share=True is forbidden on restricted daemon IPC socket"
            )
        raw_space = request.get("space_id")
        space_id = (
            str(raw_space).strip().lower()
            if isinstance(raw_space, str) and raw_space.strip()
            else None
        )
        spaces_reg = load_spaces()
        is_local_only = bool(request.get("local_only", False)) or spaces_reg.is_local_only_space(
            space_id
        )
        if bool(request.get("_token_remote_readonly", False)) and is_local_only:
            raise PermissionError("Remote session cannot admit records into a local_only Space")
        if share and is_local_only:
            raise PermissionError(
                f"Refusing to share record from local_only space {space_id or '(local_only)'!r}"
            )
        raw_topic = request.get("topic")
        topic = (str(raw_topic).strip() if raw_topic is not None else "record") or "record"
        if len(topic) > 64:
            raise ValueError("record_admit topic exceeds 64 character limit")
        record_id = admit_record(
            user_control_dir(self.user_id),
            text,
            space_id=space_id,
            local_only=is_local_only,
        )
        peers_notified = 0
        if share:
            from syke.net.devices import (
                active_peer_pubkeys,
                load_devices_state,
                load_or_create_device_identity,
            )
            from syke.net.relay_ws import run_async
            from syke.net.sync import drain_outbox_only, queue_envelope_to_peers

            state = load_devices_state()
            peers = active_peer_pubkeys(state)
            if peers:
                dev = load_or_create_device_identity()
                queued = queue_envelope_to_peers(
                    msg_type="peer/note",
                    payload={
                        "topic": topic,
                        "summary": text[:2000],
                        "origin_device": dev.pubkey_hex,
                        "no_rebroadcast": True,
                    },
                    target_pubkeys=peers,
                    ttl_s=14 * 86400,
                    hop_count=1,
                    priority=30,
                )
                peers_notified = len(queued)
                if queued:
                    if self._net_runtime is not None:
                        self._net_runtime.poke()
                    else:
                        try:
                            run_async(asyncio.wait_for(drain_outbox_only(), timeout=5.0))
                        except Exception:
                            pass
        return {
            "ok": True,
            "record_id": record_id,
            "shared": share,
            "peers_notified": peers_notified,
        }

    def _ensure_thread_manager(self):
        if self._thread_manager is None:
            from syke.config import user_control_dir
            from syke.runtime.threads import ThreadManager

            self._thread_manager = ThreadManager(user_control_dir(self.user_id) / "threads.sqlite")
        return self._thread_manager

    def _push_thread_sync_to_remotes(
        self,
        thread_id: str,
        *,
        include_threads_list: bool = True,
        notify: bool = False,
    ) -> int:
        tm = self._thread_manager
        if tm is None or not thread_id:
            return 0
        try:
            from syke.net.sync import push_thread_sync_to_remotes

            poke = self._net_runtime.poke if self._net_runtime is not None else None
            return push_thread_sync_to_remotes(
                thread_id,
                thread_manager=tm,
                on_outbox_ready=poke,
                include_threads_list=include_threads_list,
                notify=notify,
            )
        except Exception as exc:
            logger.debug(
                "Remote thread sync push failed for %s: %s",
                thread_id,
                exc,
                extra={"tag": "NET"},
            )
            return 0

    def _on_worker_update(self, worker: dict[str, Any]) -> None:
        tm = self._thread_manager
        if tm is None:
            return
        tm.upsert_worker(worker)
        tid = str(worker.get("thread_id") or "").strip()
        if not tid:
            return
        get_subs = getattr(tm, "get_remote_subscribers", None)
        if not callable(get_subs):
            return
        try:
            if not get_subs(tid):
                return
        except Exception:
            return
        status = str(worker.get("status") or "").strip().lower()
        wid = str(worker.get("worker_id") or "").strip()
        if status == "running":
            now_mono = time.monotonic()
            with self._worker_push_lock:
                prev = self._worker_push_ts.get(wid)
                if prev is not None and (now_mono - prev) < 2.0:
                    return
                self._worker_push_ts[wid] = now_mono
                if len(self._worker_push_ts) > 128:
                    cutoff = now_mono - 300.0
                    self._worker_push_ts = {
                        k: v for k, v in self._worker_push_ts.items() if v >= cutoff
                    }
            self._push_thread_sync_to_remotes(tid, include_threads_list=False)
        elif status == "canceled":
            with self._worker_push_lock:
                self._worker_push_ts.pop(wid, None)
            self._push_thread_sync_to_remotes(tid, include_threads_list=False)
        elif status in {"completed", "failed"}:
            with self._worker_push_lock:
                self._worker_push_ts.pop(wid, None)

    def _on_worker_completed(self, rec) -> None:
        tm = self._thread_manager
        if tm is None or not rec.thread_id:
            return
        if rec.status == "canceled":
            return
        worker_peer = str(getattr(rec, "target_peer", "") or "").strip()
        worker_task = str(
            getattr(rec, "label", "") or getattr(rec, "task", "") or rec.worker_id
        ).strip()
        machine_name = worker_peer or _resolve_machine_name()
        if rec.status == "completed":
            text = (rec.summary or "").strip() or "(completed)"
        else:
            text = (rec.error or rec.status_message or "Background task failed").strip()
        # If the thread is currently active, steer the live turn; otherwise append a clean message
        # directly into the thread so the user sees the result immediately over SSE!
        if tm.is_thread_active(rec.thread_id):
            worker_xml = (
                f'<worker_result worker_id="{rec.worker_id}" kind="{rec.kind}" '
                f'status="{rec.status}">\n{rec.summary or rec.error or ""}\n</worker_result>'
            )
            if tm.steer_active_turn(rec.thread_id, worker_xml, mode="follow_up"):
                rec.delivered_to_thread = True
                self._push_thread_sync_to_remotes(rec.thread_id, include_threads_list=False)
                return
        worker_meta: dict[str, Any] = {
            "worker_id": rec.worker_id,
            "kind": rec.kind,
            "worker_task": worker_task,
            "worker_peer": worker_peer,
        }
        if rec.status != "completed":
            worker_meta["error"] = text
        msg = tm.append_message(
            rec.thread_id,
            role="assistant",
            text=text,
            status="completed" if rec.status == "completed" else "error",
            status_message=rec.status_message,
            target_machine=machine_name,
            worker_meta=worker_meta,
        )
        tm.event_bus.publish(
            "thread_updated",
            {
                "thread_id": rec.thread_id,
                "thread": tm.get_thread(rec.thread_id),
                "assistant_message": msg,
            },
        )
        tm.event_bus.publish(
            "turn_done",
            {
                "thread_id": rec.thread_id,
                "msg_id": msg.get("id", ""),
                "text": text,
                "answer": text,
                "status": msg.get("status", "completed"),
                "worker_id": rec.worker_id,
                "message": msg,
            },
        )
        self._push_thread_sync_to_remotes(
            rec.thread_id,
            include_threads_list=True,
            notify=bool(getattr(rec, "notify", False)),
        )

    def _ensure_worker_manager(self):
        if self._worker_manager is None:
            from syke.runtime.workers import WorkerManager

            self._ensure_thread_manager()
            self._worker_manager = WorkerManager(
                user_id=self.user_id,
                on_update=self._on_worker_update,
                on_complete=self._on_worker_completed,
                peer_ask_fn=self._handle_ipc_peer_ask,
            )
        return self._worker_manager

    def _handle_ipc_worker_spawn(self, request: dict[str, Any]) -> dict[str, Any]:
        from syke.daemon.ipc import REMOTE_READONLY_SCOPES
        from syke.spaces import load_spaces

        is_restricted = bool(request.get("_restricted", False))
        # Enforce recursion depth strictly from server-side token metadata — never
        # trust caller-supplied request.get("worker_depth").
        token_worker_depth = max(0, int(request.get("_token_worker_depth") or 0))
        if token_worker_depth >= 1:
            raise PermissionError("Nested background workers are disabled")

        raw_scopes = request.get("_token_scopes")
        token_scopes = (
            frozenset(str(s).strip() for s in raw_scopes if str(s).strip())
            if isinstance(raw_scopes, (list, tuple, set, frozenset))
            else None
        )
        token_remote_readonly = bool(request.get("_token_remote_readonly", False)) or (
            is_restricted and token_scopes is not None and token_scopes == REMOTE_READONLY_SCOPES
        )

        task = str(request.get("task") or "").strip()
        if not task:
            raise ValueError("worker_spawn requires a non-empty task")

        thread_id = str(request.get("thread_id") or "").strip() or None
        space_id = str(request.get("space_id") or "").strip().lower() or None
        on_peer = str(request.get("on_peer") or "").strip() or None
        fork = bool(request.get("fork", False))
        untrusted = bool(request.get("untrusted", False))

        spaces_reg = load_spaces()

        if token_remote_readonly:
            if thread_id and self._thread_manager is not None:
                try:
                    th_remote = self._thread_manager.get_thread(thread_id)
                except Exception:
                    th_remote = None
                if th_remote:
                    th_remote_space = str(th_remote.get("space_id") or "").strip().lower() or None
                    if th_remote_space and spaces_reg.is_local_only_space(th_remote_space):
                        raise PermissionError(
                            "Remote read-only session cannot spawn workers on local_only Space "
                            f"thread {th_remote_space!r}"
                        )
            # Remote read-only callers can never fork sessions or access local_only Spaces.
            fork = False
            if space_id and spaces_reg.is_local_only_space(space_id):
                space_id = None
            if not on_peer:
                # Local workers spawned from remote read-only sessions are always forced into
                # the zero-network, zero-IPC, local_only-denied untrusted worker pool.
                untrusted = True

        if untrusted:
            fork = False
            if space_id and spaces_reg.is_local_only_space(space_id):
                space_id = None

        # Never trust caller-supplied parent_session_file from IPC. Resolve strictly
        # server-side from ThreadManager ONLY when fork=True, not untrusted, not
        # remote_readonly, and the thread is NOT in a local_only Space.
        parent_session_file: str | None = None
        if (
            fork
            and not untrusted
            and not token_remote_readonly
            and thread_id
            and self._thread_manager is not None
        ):
            try:
                th = self._thread_manager.get_thread(thread_id)
            except Exception:
                th = None
            if th:
                th_space = str(th.get("space_id") or "").strip().lower() or None
                th_session = str(th.get("session_file") or "").strip() or None
                is_local_only_thread = bool(
                    (th_space and spaces_reg.is_local_only_space(th_space))
                    or (space_id and spaces_reg.is_local_only_space(space_id))
                )
                if is_local_only_thread:
                    fork = False
                elif th_session:
                    parent_session_file = th_session

        wm = self._ensure_worker_manager()
        return wm.spawn(
            task=task,
            thread_id=thread_id,
            parent_session_file=parent_session_file,
            space_id=space_id,
            fork=fork,
            untrusted=untrusted,
            on_peer=on_peer,
            wait=bool(request.get("wait", False)),
            notify=bool(request.get("notify", False)),
            hop_count=int(request.get("hop_count") or 0),
            visited_pubkeys=list(request.get("visited_pubkeys") or ()),
            worker_depth=token_worker_depth,
            remote_readonly=token_remote_readonly,
        )

    def _get_runtime_executor(self):
        with self._runtime_executor_lock:
            if self._runtime_executor is None:
                from syke.llm.runtime_control import RuntimeProposalExecutor

                self._runtime_executor = RuntimeProposalExecutor()
            return self._runtime_executor

    @staticmethod
    def _scrub_secret_text(text: str, *secrets_to_scrub: str | None) -> str:
        out = str(text or "")
        for secret in secrets_to_scrub:
            if secret and secret in out:
                out = out.replace(secret, "[REDACTED]")
        return out

    def _publish_proposal_update(
        self,
        proposal: dict[str, Any],
        *,
        push_remotes: bool = True,
    ) -> None:
        tm = self._thread_manager
        if tm is None:
            return
        bus = getattr(tm, "event_bus", None)
        pid = str(proposal.get("id") or "")
        tid = str(proposal.get("thread_id") or "").strip()
        if bus is not None:
            try:
                bus.publish(
                    "proposal_update",
                    {
                        "proposal": proposal,
                        "proposal_id": pid,
                        "thread_id": tid,
                    },
                )
            except Exception as exc:
                logger.debug("Failed to publish proposal_update SSE for %s: %s", pid, exc)
        if push_remotes and tid:
            is_pending = str(proposal.get("status") or "").strip().lower() == "pending"
            self._push_thread_sync_to_remotes(tid, include_threads_list=False, notify=is_pending)

    def _on_remote_proposals(
        self,
        peer_pubkey: str,
        proposals: list[dict[str, Any]],
    ) -> None:
        """Cache sanitized remote peer proposals (bounded to 64 entries) for 1-hop web proxy."""
        pk = str(peer_pubkey or "").strip().lower()
        if not pk or not isinstance(proposals, list):
            return
        with self._remote_proposals_lock:
            for raw in proposals:
                if not isinstance(raw, dict):
                    continue
                pid = str(raw.get("id") or "").strip()
                if not pid:
                    continue
                tagged = {**raw, "peer_pubkey": pk}
                existing = self._remote_proposals.get(pid)
                if existing is not None:
                    prev_updated = float(existing[1].get("updated_at") or 0)
                    new_updated = float(tagged.get("updated_at") or 0)
                    if prev_updated > new_updated > 0:
                        continue
                self._remote_proposals.pop(pid, None)
                self._remote_proposals[pid] = (pk, tagged)
            while len(self._remote_proposals) > 64:
                oldest_pid = next(iter(self._remote_proposals))
                self._remote_proposals.pop(oldest_pid, None)

    def list_remote_proposals(self, thread_id: str | None = None) -> list[dict[str, Any]]:
        """Return cached remote peer proposals tagged with peer_pubkey."""
        tid_filter = thread_id.strip() if isinstance(thread_id, str) and thread_id.strip() else None
        now = time.time()
        out: list[dict[str, Any]] = []
        with self._remote_proposals_lock:
            for pk, prop in self._remote_proposals.values():
                if (
                    tid_filter is not None
                    and str(prop.get("thread_id") or "").strip() != tid_filter
                ):
                    continue
                item = {**prop, "peer_pubkey": pk}
                exp = float(item.get("expires_at") or 0)
                if item.get("status") == "pending" and exp > 0 and now > exp:
                    item["status"] = "expired"
                    if not item.get("result_message"):
                        item["result_message"] = "Proposal expired"
                out.append(item)
        if tid_filter is not None:
            out.sort(key=lambda p: float(p.get("created_at") or 0))
        else:
            out.sort(key=lambda p: float(p.get("created_at") or 0), reverse=True)
        return out

    def _lookup_remote_proposal(self, proposal_id: str) -> tuple[str, dict[str, Any]] | None:
        with self._remote_proposals_lock:
            entry = self._remote_proposals.get(proposal_id)
            if entry is None:
                return None
            return entry[0], dict(entry[1])

    def _proxy_remote_control_action(
        self,
        *,
        peer_pubkey: str,
        proposal: dict[str, Any],
        decision: str,
        api_key: str | None = None,
        oauth_code: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Forward a local Web UI control decision 1-hop directly to the owning peer via E2EE."""
        from syke.net.sync import send_remote_control_action

        pid = str(proposal.get("id") or "").strip()
        cur_status = str(proposal.get("status") or "pending")
        now = time.time()
        exp = float(proposal.get("expires_at") or 0)
        if cur_status == "pending" and exp > 0 and now > exp:
            cur_status = "expired"
            proposal = {**proposal, "status": "expired", "result_message": "Proposal expired"}

        machine_label = str(proposal.get("origin_machine") or "peer")
        if decision == "approve":
            if cur_status != "pending":
                return 409, {
                    "ok": False,
                    "error": f"Proposal is already {cur_status}",
                    "proposal": proposal,
                }
            optimistic = {
                **proposal,
                "status": "applying",
                "result_message": f"Sending approval to {machine_label}…",
                "peer_pubkey": peer_pubkey,
            }
        elif decision == "reject":
            if cur_status in {"applied", "rejected", "expired", "failed"}:
                return 409, {
                    "ok": False,
                    "error": f"Proposal is already {cur_status}",
                    "proposal": proposal,
                }
            if cur_status == "applying":
                return 409, {
                    "ok": False,
                    "error": "Proposal is already applying and cannot be canceled mid-flight",
                    "proposal": proposal,
                }
            optimistic = {
                **proposal,
                "status": "rejected",
                "oauth_needs_input": False,
                "result_message": "Canceled by user",
                "peer_pubkey": peer_pubkey,
            }
        elif decision == "oauth_input":
            if cur_status != "awaiting_oauth":
                return 409, {
                    "ok": False,
                    "error": f"Proposal is not awaiting OAuth input (status={cur_status})",
                    "proposal": proposal,
                }
            optimistic = {
                **proposal,
                "status": "applying",
                "oauth_needs_input": False,
                "result_message": "Completing sign-in & verifying…",
                "peer_pubkey": peer_pubkey,
            }
        else:
            return 400, {"ok": False, "error": f"Unsupported control decision: {decision!r}"}

        poke = self._net_runtime.poke if self._net_runtime is not None else None
        try:
            sent = send_remote_control_action(
                peer_pubkey,
                proposal_id=pid,
                decision=decision,
                api_key=api_key,
                oauth_code=oauth_code,
                on_outbox_ready=poke,
            )
        except ValueError as exc:
            return 403, {
                "ok": False,
                "error": self._scrub_secret_text(str(exc), api_key, oauth_code),
                "proposal": proposal,
            }
        if not sent.get("ok"):
            return 503, {
                "ok": False,
                "error": "Failed to queue control action to paired peer",
                "proposal": proposal,
            }

        with self._remote_proposals_lock:
            self._remote_proposals[pid] = (peer_pubkey, optimistic)

        tm = self._thread_manager
        bus = getattr(tm, "event_bus", None) if tm is not None else None
        if bus is not None:
            try:
                bus.publish(
                    "proposal_update",
                    {
                        "proposal": optimistic,
                        "proposal_id": pid,
                        "thread_id": str(optimistic.get("thread_id") or ""),
                        "machine": machine_label,
                        "peer_pubkey": peer_pubkey,
                    },
                )
            except Exception as exc:
                logger.debug("Failed to publish proxied proposal_update SSE for %s: %s", pid, exc)

        return 202, {
            "ok": True,
            "proposal": optimistic,
            "proxied_to_peer": peer_pubkey,
        }

    def _handle_ipc_runtime_inspect(self, request: dict[str, Any]) -> dict[str, Any]:
        from syke.llm.runtime_control import inspect_runtime_state

        raw_provider = request.get("provider")
        provider = (
            str(raw_provider).strip()
            if isinstance(raw_provider, str) and raw_provider.strip()
            else None
        )
        check_pi_updates_flag = bool(
            request.get("check_pi_updates") or request.get("check_pi_updates_flag")
        )
        raw_live = request.get("live_models")
        live_models = True if raw_live is None else bool(raw_live)
        return inspect_runtime_state(
            provider=provider,
            check_pi_updates_flag=check_pi_updates_flag,
            live_models=live_models,
        )

    def _handle_ipc_runtime_propose(self, request: dict[str, Any]) -> dict[str, Any]:
        from syke.llm.runtime_control import PROPOSAL_TTL_S, validate_and_normalize_proposal
        from syke.runtime.threads import strip_proposal_secrets

        if int(request.get("_token_worker_depth") or 0) >= 1:
            raise PermissionError("Background workers cannot create runtime control proposals")
        if int(request.get("_token_hop_count") or 0) > 1:
            raise PermissionError("Runtime control proposals are forbidden beyond 1 hop")

        action = str(request.get("action") or "").strip()
        raw_params = request.get("params")
        safe_params = strip_proposal_secrets(raw_params if isinstance(raw_params, dict) else {})
        thread_id = str(request.get("thread_id") or "").strip()
        if not thread_id:
            raise PermissionError("runtime_propose requires a non-empty interactive thread_id")

        tm = self._ensure_thread_manager()
        is_remote_ro = bool(request.get("_remote_readonly"))

        if is_remote_ro:
            from syke.spaces import load_spaces

            spaces_reg = load_spaces()
            th = tm.get_thread(thread_id)
            if th is not None and spaces_reg.is_local_only_space(th.get("space_id")):
                raise PermissionError(
                    "Remote read-only session cannot create runtime proposal on local_only thread"
                )

        # Rate-limit cap on currently non-expired pending proposals: max 3/thread, max 10 globally.
        thread_pending = [
            p
            for p in tm.list_proposals(thread_id=thread_id, limit=200)
            if p.get("status") == "pending"
        ]
        if len(thread_pending) >= 3:
            raise ValueError(
                "Too many pending runtime proposals; approve or cancel existing cards first."
            )
        global_pending = [
            p for p in tm.list_proposals(thread_id=None, limit=200) if p.get("status") == "pending"
        ]
        if len(global_pending) >= 10:
            raise ValueError(
                "Too many pending runtime proposals; approve or cancel existing cards first."
            )

        if action == "start_oauth" and is_remote_ro and "prefer_device_code" not in safe_params:
            safe_params = {**safe_params, "prefer_device_code": True}

        origin_machine = _resolve_machine_name()
        title, normalized_params, needs_api_key = validate_and_normalize_proposal(
            action=action,
            params=safe_params,
            origin_machine=origin_machine,
        )
        proposal = tm.create_proposal(
            thread_id=thread_id,
            action=action,
            title=title,
            params=normalized_params,
            needs_api_key=bool(needs_api_key),
            origin_machine=origin_machine,
            ttl_s=float(PROPOSAL_TTL_S),
        )
        self._publish_proposal_update(proposal, push_remotes=True)
        return proposal

    def approve_runtime_proposal(
        self,
        proposal_id: str,
        *,
        api_key: str | None = None,
        oauth_code: str | None = None,
        on_result_cb: Callable[[dict[str, Any]], None] | None = None,
        allow_remote_proxy: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        """Approve a pending runtime control proposal and execute it asynchronously."""
        pid = str(proposal_id or "").strip()
        if not pid:
            return 404, {"ok": False, "error": "Proposal not found"}

        clean_api_key = api_key.strip() if isinstance(api_key, str) and api_key.strip() else None
        clean_oauth_code = (
            oauth_code.strip() if isinstance(oauth_code, str) and oauth_code.strip() else None
        )

        tm = self._ensure_thread_manager()
        claim_state, proposal = tm.claim_proposal_for_apply(pid)
        if claim_state == "not_found" or proposal is None:
            if allow_remote_proxy:
                remote_hit = self._lookup_remote_proposal(pid)
                if remote_hit is not None:
                    return self._proxy_remote_control_action(
                        peer_pubkey=remote_hit[0],
                        proposal=remote_hit[1],
                        decision="approve",
                        api_key=clean_api_key,
                        oauth_code=clean_oauth_code,
                    )
            return 404, {"ok": False, "error": "Proposal not found"}
        if claim_state != "claimed":
            cur_status = str(proposal.get("status") or "unknown")
            return 409, {
                "ok": False,
                "error": f"Proposal is already {cur_status}",
                "proposal": proposal,
            }

        if callable(on_result_cb):
            with self._proposal_result_cbs_lock:
                self._proposal_result_cbs[pid] = on_result_cb

        self._publish_proposal_update(proposal, push_remotes=True)
        if callable(on_result_cb):
            try:
                on_result_cb(proposal)
            except Exception as exc:
                logger.debug("Proposal result callback failed for %s: %s", pid, exc)

        def _notify(updated: dict[str, Any]) -> None:
            self._publish_proposal_update(updated, push_remotes=True)
            if callable(on_result_cb):
                try:
                    on_result_cb(updated)
                except Exception as exc:
                    logger.debug("Proposal update callback failed for %s: %s", pid, exc)

        def _on_update(update: dict[str, Any]) -> None:
            if not isinstance(update, dict):
                return
            latest = tm.get_proposal(pid)
            if latest is not None and latest.get("status") == "rejected":
                return
            kwargs: dict[str, Any] = {}
            if "status" in update and update["status"] is not None:
                kwargs["status"] = str(update["status"])
            if "result_message" in update and update["result_message"] is not None:
                kwargs["result_message"] = self._scrub_secret_text(
                    str(update["result_message"]), clean_api_key
                )
            elif "message" in update and update["message"] is not None:
                kwargs["result_message"] = self._scrub_secret_text(
                    str(update["message"]), clean_api_key
                )
            if "oauth_url" in update and update["oauth_url"] is not None:
                kwargs["oauth_url"] = str(update["oauth_url"])
            if "oauth_code" in update and update["oauth_code"] is not None:
                kwargs["oauth_code"] = str(update["oauth_code"])
            if "oauth_instructions" in update and update["oauth_instructions"] is not None:
                kwargs["oauth_instructions"] = self._scrub_secret_text(
                    str(update["oauth_instructions"]), clean_api_key
                )
            if "oauth_needs_input" in update and update["oauth_needs_input"] is not None:
                kwargs["oauth_needs_input"] = bool(update["oauth_needs_input"])
            if "oauth_input_prompt" in update and update["oauth_input_prompt"] is not None:
                kwargs["oauth_input_prompt"] = str(update["oauth_input_prompt"])
            if not kwargs:
                return
            updated = tm.update_proposal(pid, **kwargs)
            if updated is not None:
                _notify(updated)

        def _run_proposal() -> None:
            try:
                executor = self._get_runtime_executor()
                result = executor.execute_proposal(
                    proposal,
                    api_key=clean_api_key,
                    on_update=_on_update,
                )
                if isinstance(result, dict):
                    raw_status = result.get("status")
                    if isinstance(raw_status, str) and raw_status.strip():
                        final_status = raw_status.strip()
                    else:
                        final_status = "applied" if result.get("ok") else "failed"
                    raw_msg = (
                        result.get("result_message")
                        or result.get("message")
                        or result.get("error")
                        or ""
                    )
                    final_msg = self._scrub_secret_text(str(raw_msg), clean_api_key)
                    latest = tm.get_proposal(pid)
                    if latest is not None and latest.get("status") == "rejected":
                        return
                    needs_persist = (
                        latest is None
                        or latest.get("status") in {"applying", "awaiting_oauth"}
                        or latest.get("status") != final_status
                        or (final_msg and latest.get("result_message") != final_msg)
                    )
                    if needs_persist:
                        final_kwargs: dict[str, Any] = {
                            "status": final_status,
                            "result_message": final_msg,
                        }
                        if final_status in {"applied", "failed", "rejected", "expired"}:
                            final_kwargs["oauth_needs_input"] = False
                        for key in (
                            "oauth_url",
                            "oauth_code",
                            "oauth_instructions",
                            "oauth_input_prompt",
                        ):
                            if key in result and result[key] is not None:
                                final_kwargs[key] = self._scrub_secret_text(
                                    str(result[key]), clean_api_key
                                )
                        if (
                            "oauth_needs_input" in result
                            and result["oauth_needs_input"] is not None
                        ):
                            final_kwargs["oauth_needs_input"] = bool(result["oauth_needs_input"])
                        final_prop = tm.update_proposal(pid, **final_kwargs)
                        if final_prop is not None:
                            _notify(final_prop)
            except Exception as exc:
                latest = tm.get_proposal(pid)
                if latest is not None and latest.get("status") == "rejected":
                    return
                safe_err = self._scrub_secret_text(
                    str(exc) or "Proposal execution failed", clean_api_key
                )
                logger.warning(
                    "Runtime proposal %s execution failed (%s)",
                    pid,
                    type(exc).__name__,
                    extra={"tag": "CONF"},
                )
                failed_prop = tm.update_proposal(
                    pid,
                    status="failed",
                    result_message=safe_err,
                    oauth_needs_input=False,
                )
                if failed_prop is not None:
                    _notify(failed_prop)
            finally:
                with self._proposal_result_cbs_lock:
                    self._proposal_result_cbs.pop(pid, None)

        threading.Thread(
            target=_run_proposal,
            name=f"syke-proposal-{pid[:16]}",
            daemon=True,
        ).start()
        return 202, {"ok": True, "proposal": proposal}

    def reject_runtime_proposal(
        self,
        proposal_id: str,
        *,
        allow_remote_proxy: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        """Reject a pending or awaiting_oauth runtime control proposal."""
        pid = str(proposal_id or "").strip()
        if not pid:
            return 404, {"ok": False, "error": "Proposal not found"}

        tm = self._ensure_thread_manager()
        existing = tm.get_proposal(pid)
        if existing is None:
            if allow_remote_proxy:
                remote_hit = self._lookup_remote_proposal(pid)
                if remote_hit is not None:
                    return self._proxy_remote_control_action(
                        peer_pubkey=remote_hit[0],
                        proposal=remote_hit[1],
                        decision="reject",
                    )
            return 404, {"ok": False, "error": "Proposal not found"}

        cur_status = str(existing.get("status") or "")
        if cur_status in {"applied", "rejected", "expired", "failed"}:
            return 409, {
                "ok": False,
                "error": f"Proposal is already {cur_status}",
                "proposal": existing,
            }
        if cur_status == "applying":
            return 409, {
                "ok": False,
                "error": "Proposal is already applying and cannot be canceled mid-flight",
                "proposal": existing,
            }
        if cur_status not in {"pending", "awaiting_oauth"}:
            return 409, {
                "ok": False,
                "error": f"Proposal cannot be canceled in status {cur_status}",
                "proposal": existing,
            }

        # Persist terminal "rejected" FIRST so concurrent executor callbacks never overwrite it.
        updated = tm.update_proposal(
            pid,
            status="rejected",
            result_message="Canceled by user",
            oauth_needs_input=False,
        )

        if cur_status == "awaiting_oauth":
            try:
                self._get_runtime_executor().cancel_oauth(pid)
            except Exception as exc:
                logger.debug("cancel_oauth for %s skipped: %s", pid, exc)

        if updated is not None:
            self._publish_proposal_update(updated, push_remotes=True)
            if allow_remote_proxy:
                with self._proposal_result_cbs_lock:
                    cb = self._proposal_result_cbs.get(pid)
                if callable(cb):
                    try:
                        cb(updated)
                    except Exception as exc:
                        logger.debug("Proposal reject callback failed for %s: %s", pid, exc)
        return 200, {"ok": True, "proposal": updated or existing}

    def submit_runtime_oauth_input(
        self,
        proposal_id: str,
        value: str,
        *,
        on_result_cb: Callable[[dict[str, Any]], None] | None = None,
        allow_remote_proxy: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        """Forward user OAuth callback URL or code to an active OAuth proposal."""
        pid = str(proposal_id or "").strip()
        if not pid:
            return 404, {"ok": False, "error": "Proposal not found"}

        clean_val = str(value or "").strip()
        tm = self._ensure_thread_manager()
        existing = tm.get_proposal(pid)
        if existing is None:
            if allow_remote_proxy:
                remote_hit = self._lookup_remote_proposal(pid)
                if remote_hit is not None:
                    return self._proxy_remote_control_action(
                        peer_pubkey=remote_hit[0],
                        proposal=remote_hit[1],
                        decision="oauth_input",
                        oauth_code=clean_val,
                    )
            return 404, {"ok": False, "error": "Proposal not found"}

        cur_status = str(existing.get("status") or "")
        if cur_status != "awaiting_oauth":
            return 409, {
                "ok": False,
                "error": f"Proposal is not awaiting OAuth input (status={cur_status})",
                "proposal": existing,
            }

        raw_res = self._get_runtime_executor().submit_oauth_input(pid, clean_val)
        if isinstance(raw_res, tuple) and len(raw_res) == 2:
            ok = bool(raw_res[0])
            msg = str(raw_res[1] or "")
        else:
            ok = bool(raw_res)
            msg = "Completing sign-in & verifying…" if ok else "No active OAuth input prompt"
        safe_msg = self._scrub_secret_text(msg, clean_val)
        if ok:
            status_msg = "Completing sign-in & verifying…"
            updated = tm.update_proposal(
                pid,
                status="applying",
                oauth_needs_input=False,
                result_message=status_msg,
            )
            if updated is not None:
                self._publish_proposal_update(updated, push_remotes=True)
                with self._proposal_result_cbs_lock:
                    active_cb = self._proposal_result_cbs.get(pid)
                notified_cbs: list[Callable[[dict[str, Any]], None]] = []
                for cb in (on_result_cb, active_cb):
                    if callable(cb) and cb not in notified_cbs:
                        notified_cbs.append(cb)
                        try:
                            cb(updated)
                        except Exception as exc:
                            logger.debug("OAuth input callback failed for %s: %s", pid, exc)
            return 200, {
                "ok": True,
                "message": status_msg,
                "proposal": updated or existing,
            }
        return 409, {
            "ok": False,
            "error": safe_msg or "No active OAuth input prompt",
            "proposal": existing,
        }

    def _start_ipc_server(self) -> None:
        """Start both the host IPC server and the token-scoped restricted sandbox IPC server."""
        try:
            from syke.daemon.ipc import (
                DaemonIpcServer,
                ro_socket_path_for_user,
                set_active_scoped_registry,
                socket_path_for_user,
            )

            common_handlers: dict[str, Any] = {
                "peer_list_handler": self._handle_ipc_peer_list,
                "peer_ping_handler": self._handle_ipc_peer_ping,
                "peer_ask_handler": self._handle_ipc_peer_ask,
                "peer_jobs_handler": self._handle_ipc_peer_jobs,
                "peer_job_get_handler": self._handle_ipc_peer_job_get,
                "peer_notes_handler": self._handle_ipc_peer_notes,
                "peer_inspect_handler": self._handle_ipc_peer_inspect,
                "memex_peer_handler": self._handle_ipc_memex_peer,
                "status_snapshot_handler": self._handle_ipc_status_snapshot,
                "page_save_handler": self._handle_ipc_page_save,
                "page_list_handler": self._handle_ipc_page_list,
                "page_remove_handler": self._handle_ipc_page_remove,
                "record_admit_handler": self._handle_ipc_record_admit,
                "worker_spawn_handler": self._handle_ipc_worker_spawn,
                "runtime_inspect_handler": self._handle_ipc_runtime_inspect,
                "runtime_propose_handler": self._handle_ipc_runtime_propose,
            }

            server = DaemonIpcServer(
                self.user_id,
                self._handle_ipc_ask,
                self._handle_ipc_runtime_status,
                self._handle_ipc_net_poke,
                allow_privileged=True,
                **common_handlers,
            )
            if server.start():
                self._ipc_server = server
                logger.info(
                    "ask server listening at %s",
                    socket_path_for_user(self.user_id),
                    extra={"tag": "IPC"},
                )
                registry = self._ensure_scoped_registry()
                ro_path = ro_socket_path_for_user(self.user_id)
                ro_server = DaemonIpcServer(
                    self.user_id,
                    allow_privileged=False,
                    socket_path=ro_path,
                    token_registry=registry,
                    **common_handlers,
                )
                if ro_server.start():
                    self._ro_ipc_server = ro_server
                    set_active_scoped_registry(self.user_id, registry, ro_server.socket_path)
                    logger.info(
                        "restricted sandbox IPC listening at %s",
                        ro_server.socket_path,
                        extra={"tag": "IPC"},
                    )
                else:
                    self._ro_ipc_server = None
                    set_active_scoped_registry(self.user_id, None)
            else:
                self._ipc_server = None
                self._ro_ipc_server = None
                set_active_scoped_registry(self.user_id, None)
        except Exception as e:
            logger.error("IPC server failed to start: %s", e, extra={"tag": "ERROR"})
            self._ipc_server = None
            self._ro_ipc_server = None

    def _ensure_process_markers(self) -> None:
        expected_pid = str(os.getpid())
        try:
            current_pid = PIDFILE.read_text().strip() if PIDFILE.exists() else None
        except OSError:
            current_pid = None
        if current_pid != expected_pid:
            _write_pid()

        # Auto-recover warm synthesis Pi runtime if it died without disturbing
        # foreground pools or active background workers.
        if self._pi_runtime is not None:
            try:
                status = self._pi_runtime.status()
                if not status.get("alive"):
                    logger.info("warm runtime dead; restarting synthesis only", extra={"tag": "PI"})
                    self._stop_pi_runtime(include_pools=False)
                    self._start_pi_runtime(prewarm_foreground=False)
            except Exception:
                logger.info(
                    "warm runtime unreachable; restarting synthesis only", extra={"tag": "PI"}
                )
                self._stop_pi_runtime(include_pools=False)
                self._start_pi_runtime(prewarm_foreground=False)
        else:
            logger.info("warm runtime missing; starting", extra={"tag": "PI"})
            self._start_pi_runtime()

        ipc_server = self._ipc_server
        ro_server = self._ro_ipc_server
        ipc_missing = False
        ipc_unreachable = False
        if ipc_server is not None:
            ipc_missing = not ipc_server.socket_path.exists()
            if not ipc_missing:
                try:
                    from syke.daemon.ipc import daemon_ipc_status

                    ipc_status = daemon_ipc_status(self.user_id)
                    ipc_unreachable = not bool(ipc_status.get("reachable"))
                except Exception:
                    logger.debug("IPC socket reachability probe failed", exc_info=True)
                    ipc_unreachable = True
        ro_missing = ro_server is not None and not ro_server.socket_path.exists()
        if (ipc_server is not None and (ipc_missing or ipc_unreachable)) or ro_missing:
            reason = "socket path missing" if (ipc_missing or ro_missing) else "socket unreachable"
            logger.info("%s; rebinding daemon IPC sockets", reason, extra={"tag": "IPC"})
            self._stop_ipc_server(clear_tokens=False)
            self._start_ipc_server()

    def _stop_ipc_server(self, *, clear_tokens: bool = True) -> None:
        from syke.daemon.ipc import set_active_scoped_registry

        set_active_scoped_registry(self.user_id, None)
        if self._ro_ipc_server is not None:
            try:
                self._ro_ipc_server.stop()
                logger.info("restricted sandbox IPC stopped", extra={"tag": "IPC"})
            except Exception as e:
                logger.error("Restricted IPC server stop failed: %s", e, extra={"tag": "ERROR"})
            self._ro_ipc_server = None
        if clear_tokens and self._scoped_ipc_registry is not None:
            self._scoped_ipc_registry.clear()
        if self._ipc_server is not None:
            try:
                self._ipc_server.stop()
                logger.info("ask server stopped", extra={"tag": "IPC"})
            except Exception as e:
                logger.error("IPC server stop failed: %s", e, extra={"tag": "ERROR"})
            self._ipc_server = None

    def _ask_worker_supervisor(self):
        if self._ask_workers is None:
            from syke.daemon.ask_workers import DaemonAskWorkerSupervisor

            self._ask_workers = DaemonAskWorkerSupervisor()
        return self._ask_workers

    def _stop_ask_workers(self) -> None:
        if self._ask_workers is not None:
            try:
                self._ask_workers.stop()
                logger.info("ask workers stopped", extra={"tag": "IPC"})
            except Exception as e:
                logger.error("ask worker stop failed: %s", e, extra={"tag": "ERROR"})
            self._ask_workers = None

    def _start_web_server(self) -> None:
        """Start the local loopback Syke web UI & API server on 127.0.0.1.

        Important behavior contract:
        - The daemon is not only a periodic sync loop; it also hosts the
          local timeline, saved pages, ask, and non-admin pairing surface while running.
        - Users who install/setup and run `syke setup daemon start` should be able
          to open the web UI (`syke setup web --open`) without any extra web process.
        - Set `SYKE_WEB_ENABLED=0` only when intentionally disabling UI serve.
        """
        try:
            import inspect as _inspect

            from syke.config import WEB_ENABLED, WEB_PORT, user_syke_db_path
            from syke.daemon.web import SykeWebServer

            if not WEB_ENABLED:
                logger.info("web server disabled by config", extra={"tag": "WEB"})
                return

            def _local_ask(
                question: str,
                on_event: Any = None,
                *,
                thinking_level: str | None = None,
                cancel_event: threading.Event | None = None,
                context_id: str | None = None,
                session_file: str | Path | None = None,
                space_id: str | None = None,
                interactive_thread: bool = False,
                on_runtime_ready: Any = None,
                active_workers_summary: str = "",
            ) -> tuple[str, dict[str, object]]:
                db_path = str(user_syke_db_path(self.user_id))
                call_kwargs: dict[str, Any] = {"thinking_level": thinking_level}
                optional_kwargs = {
                    "cancel_event": cancel_event,
                    "context_id": context_id,
                    "session_file": session_file,
                    "space_id": space_id,
                    "interactive_thread": interactive_thread,
                    "on_runtime_ready": on_runtime_ready,
                    "active_workers_summary": active_workers_summary,
                }
                try:
                    sig = _inspect.signature(self._handle_ipc_ask)
                    accepts_var_kw = any(
                        p.kind == _inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                    )
                    for k, v in optional_kwargs.items():
                        if v is not None and (v is not False or k == "interactive_thread"):
                            if accepts_var_kw or k in sig.parameters:
                                call_kwargs[k] = v
                except (TypeError, ValueError):
                    pass
                return self._handle_ipc_ask(
                    db_path,
                    question,
                    on_event,
                    **call_kwargs,
                )

            html_path = Path(__file__).resolve().parent.parent / "runtime" / "web" / "index.html"
            tm = self._ensure_thread_manager()
            wm = self._ensure_worker_manager()
            self._web_server = SykeWebServer(
                self.user_id,
                WEB_PORT,
                html_path,
                local_ask_fn=_local_ask,
                poke_net_fn=self._handle_ipc_net_poke,
                thread_manager=tm,
                worker_manager=wm,
                peer_ask_fn=self._handle_ipc_peer_ask,
            )
            set_rc = getattr(self._web_server, "set_runtime_control_handlers", None)
            if callable(set_rc):
                rc_kwargs: dict[str, Any] = {
                    "approve": self.approve_runtime_proposal,
                    "reject": self.reject_runtime_proposal,
                    "oauth_input": self.submit_runtime_oauth_input,
                }
                try:
                    sig = _inspect.signature(set_rc)
                    if "list_remote" in sig.parameters or any(
                        p.kind == _inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                    ):
                        rc_kwargs["list_remote"] = self.list_remote_proposals
                except (TypeError, ValueError):
                    pass
                set_rc(**rc_kwargs)
            if self._web_server.start():
                logger.info("local web UI at %s", self._web_server.url, extra={"tag": "WEB"})
            else:
                self._web_server = None
        except Exception as e:
            logger.error("web server failed to start: %s", e, extra={"tag": "ERROR"})
            self._web_server = None

    def _stop_web_server(self) -> None:
        if self._web_server is not None:
            try:
                self._web_server.stop()
                logger.info("web server stopped", extra={"tag": "WEB"})
            except Exception as e:
                logger.error("web server stop failed: %s", e, extra={"tag": "ERROR"})
            self._web_server = None

    def _handle_ipc_ask(
        self,
        syke_db_path: str,
        question: str,
        on_event,
        *,
        thinking_level: str | None = None,
        cancel_event: threading.Event | None = None,
        context_id: str | None = None,
        session_file: str | Path | None = None,
        space_id: str | None = None,
        interactive_thread: bool = False,
        on_runtime_ready=None,
        active_workers_summary: str = "",
    ) -> tuple[str, dict[str, object]]:
        from syke.cli_support.context import get_db
        from syke.config import user_syke_db_path
        from syke.daemon.ipc import socket_path_for_user
        from syke.llm.backends.pi_ask import pi_ask

        expected_db = Path(user_syke_db_path(self.user_id)).expanduser().resolve(strict=False)
        requested_db = Path(syke_db_path).expanduser().resolve(strict=False)
        if requested_db != expected_db:
            raise ValueError(f"daemon IPC rejected syke_db_path outside user scope: {requested_db}")

        if cancel_event is not None and cancel_event.is_set():
            return "Canceled.", {
                "backend": "pi",
                "canceled": True,
                "state": "canceled",
                "error": "canceled",
            }

        transport_details = {
            "daemon_pid": os.getpid(),
            "ipc_socket_path": str(socket_path_for_user(self.user_id)),
        }

        # Preserve explicit test-injected worker supervisors when _runtime_lock is held.
        if (
            not interactive_thread
            and self._ask_workers is not None
            and not self._runtime_lock.acquire(blocking=False)
        ):
            worker_extra_env: dict[str, str] = {"SYKE_USER": self.user_id}
            if thinking_level:
                worker_extra_env["SYKE_ASK_THINKING_LEVEL"] = thinking_level
            worker_token: str | None = None
            if self._ro_ipc_server is not None:
                from syke.daemon.ipc import AMBIENT_SANDBOX_SCOPES

                worker_token = self.register_scoped_token(scopes=AMBIENT_SANDBOX_SCOPES)
                worker_extra_env["SYKE_DAEMON_RO_SOCKET"] = str(self._ro_ipc_server.socket_path)
                worker_extra_env["SYKE_IPC_TOKEN"] = worker_token
            try:
                return self._ask_worker_supervisor().ask(
                    user_id=self.user_id,
                    syke_db_path=syke_db_path,
                    question=question,
                    on_event=on_event,
                    transport_details={
                        **transport_details,
                        "routing_reason": "warm_runtime_busy",
                    },
                    extra_env=worker_extra_env,
                )
            finally:
                if worker_token is not None:
                    self.revoke_scoped_token(worker_token)
        elif not interactive_thread and self._ask_workers is not None:
            # Release the lock immediately; foreground pool manages its own concurrency.
            self._runtime_lock.release()

        request_db = None
        try:
            request_db = get_db(self.user_id)
            return pi_ask(
                request_db,
                self.user_id,
                question,
                on_event=on_event,
                thinking_level=thinking_level,
                cancel_event=cancel_event,
                context_id=context_id,
                session_file=session_file,
                space_id=space_id,
                interactive_thread=interactive_thread,
                use_pool=True,
                on_runtime_ready=on_runtime_ready,
                active_workers_summary=active_workers_summary,
                transport="daemon_ipc",
                transport_details={
                    **transport_details,
                    "routing_reason": "warm_runtime",
                    "pool": "foreground",
                },
            )
        finally:
            if request_db is not None:
                request_db.close()

    def _handle_ipc_runtime_status(self) -> dict[str, object]:
        runtime = self._pi_runtime
        net_status = self._net_runtime.status() if self._net_runtime is not None else None
        pools_status: dict[str, object] | None = None
        try:
            from syke.runtime.pool import get_runtime_pools

            pools_status = get_runtime_pools().status()
        except Exception:
            pools_status = None
        if runtime is None:
            return {
                "alive": False,
                "busy": False,
                "provider": None,
                "model": None,
                "pid": None,
                "uptime_s": None,
                "binding_error": None,
                "net": net_status,
                "pools": pools_status,
            }
        try:
            return {
                **cast(dict[str, object], runtime.status()),
                "busy": self._runtime_lock.locked(),
                "net": net_status,
                "pools": pools_status,
            }
        except Exception as exc:
            return {
                "alive": False,
                "busy": self._runtime_lock.locked(),
                "provider": None,
                "model": None,
                "pid": None,
                "uptime_s": None,
                "binding_error": str(exc),
                "net": net_status,
                "pools": pools_status,
            }

    def _signal_handler(self, signum: int, frame: object) -> None:
        self.stop()


# --- PID file helpers ---


def _write_pid() -> None:
    PIDFILE.parent.mkdir(parents=True, exist_ok=True)
    PIDFILE.write_text(str(os.getpid()))


class DaemonInstanceLocked(RuntimeError):
    """Raised when another daemon instance already holds the daemon lock."""


def _cycle_failure_wait_seconds(error: str, interval: int) -> int:
    """Back off smoothly for setup/configuration errors; retry transient errors quickly."""
    normalized = error.lower()
    configuration_markers = (
        "no pi model is configured",
        "provider verification failed",
        "no provider",
        "api key",
        "auth",
    )
    if any(marker in normalized for marker in configuration_markers):
        return max(60, interval)
    return min(interval, 5)


def _acquire_daemon_lock() -> TextIO:
    LOCKFILE.parent.mkdir(parents=True, exist_ok=True)
    handle = LOCKFILE.open("a+", encoding="utf-8")
    try:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        elif msvcrt is not None:  # pragma: no cover - Windows
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except (BlockingIOError, OSError) as exc:
        handle.close()
        raise DaemonInstanceLocked("another daemon instance already holds the lock") from exc
    handle.seek(0)
    handle.truncate()
    handle.write(str(os.getpid()))
    handle.flush()
    return handle


def _release_daemon_lock(handle: TextIO | None) -> None:
    if handle is None:
        return
    try:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        elif msvcrt is not None:  # pragma: no cover - Windows
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    except OSError:
        pass
    try:
        handle.close()
    except OSError:
        pass


def _unlink_pidfile() -> bool:
    try:
        PIDFILE.unlink(missing_ok=True)
    except OSError:
        return False
    return True


def _pid_looks_like_syke(pid: int) -> bool | None:
    try:
        result = subprocess.run(
            ["ps", "-ww", "-o", "command=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return None

    command = result.stdout.strip().lower()
    if not command:
        return None
    return _looks_like_syke_daemon_command(command)


def _looks_like_syke_daemon_command(command: str) -> bool:
    try:
        tokens = [token.lower() for token in shlex.split(command)]
    except ValueError:
        tokens = command.lower().split()
    if not tokens:
        return False

    has_daemon_run = False
    for idx in range(len(tokens) - 1):
        if tokens[idx] == "daemon" and tokens[idx + 1] == "run":
            has_daemon_run = True
            break
    if not has_daemon_run:
        return False

    if any(Path(token).name == "syke" for token in tokens):
        return True
    for idx, token in enumerate(tokens[:-1]):
        if token == "-m" and tokens[idx + 1] == "syke":
            return True
    return False


def _pid_is_safe_daemon_target(pid: int) -> bool:
    """Return True only when process identity matches expected Syke daemon signature."""
    if pid <= 0 or pid == os.getpid():
        return False
    if _pid_looks_like_syke(pid) is True:
        return True

    if sys.platform == "darwin":
        metadata = launchd_metadata()
        launchd_pid = metadata.get("pid")
        launchd_state = metadata.get("state")
        if (
            metadata.get("registered")
            and launchd_state == "running"
            and isinstance(launchd_pid, int)
            and launchd_pid == pid
        ):
            return True
    else:
        metadata = systemd_metadata()
        systemd_pid = metadata.get("pid")
        active_state = metadata.get("active_state")
        if (
            metadata.get("registered")
            and active_state == "active"
            and isinstance(systemd_pid, int)
            and systemd_pid == pid
        ):
            return True
    return False


def is_running() -> tuple[bool, int | None]:
    """Check if daemon is running. Returns (running, pid)."""
    if not PIDFILE.exists():
        return False, None
    try:
        pid = int(PIDFILE.read_text().strip())
    except (ValueError, OSError):
        _unlink_pidfile()
        return False, None
    try:
        os.kill(pid, 0)
    except PermissionError:
        pass
    except OSError:
        _unlink_pidfile()
        return False, None
    if pid == os.getpid():
        return True, pid
    if _pid_looks_like_syke(pid) is False:
        _unlink_pidfile()
        return False, None
    return True, pid


# --- launchd helpers ---


def generate_plist(user_id: str, interval: int = DAEMON_INTERVAL) -> str:
    """Generate a LaunchAgent using the resolved background-safe launcher.

    Auth is not baked into the plist. Runtime provider resolution follows the
    current Syke state instead of preserving setup-time credentials.
    """
    from syke.runtime.locator import ensure_syke_launcher, resolve_background_syke_runtime

    log_path = str(LOG_PATH)
    runtime = resolve_background_syke_runtime()
    launcher_path = ensure_syke_launcher(runtime)
    program_args = (
        f"        <string>{launcher_path}</string>\n"
        f"        <string>--user</string>\n"
        f"        <string>{user_id}</string>\n"
        f"        <string>daemon</string>\n"
        f"        <string>run</string>\n"
        f"        <string>--interval</string>\n"
        f"        <string>{interval}</string>"
    )

    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{LAUNCHD_LABEL}</string>
    <key>ProgramArguments</key>
    <array>
{program_args}
    </array>
    <key>KeepAlive</key>
    <true/>
    <key>RunAtLoad</key>
    <true/>
    <key>ThrottleInterval</key>
    <integer>30</integer>
    <key>StandardOutPath</key>
    <string>{log_path}</string>
    <key>StandardErrorPath</key>
    <string>{log_path}</string>
</dict>
</plist>
"""


def install_launchd(user_id: str, interval: int = DAEMON_INTERVAL) -> Path:
    """Write plist and load the LaunchAgent. Returns plist path."""
    plist_content = generate_plist(user_id, interval=interval)
    PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    PLIST_PATH.write_text(plist_content)
    os.chmod(PLIST_PATH, 0o600)
    LOG_PATH.touch(exist_ok=True)
    os.chmod(LOG_PATH, 0o600)

    # Clear stale registrations before loading the fresh LaunchAgent.
    _clear_launchd_registration()
    subprocess.run(
        ["launchctl", "enable", _launchd_service_target()],
        check=False,
        capture_output=True,
        text=True,
    )
    _bootstrap_launchd()
    return PLIST_PATH


def uninstall_launchd() -> bool:
    """Unload and remove the LaunchAgent. Returns True if removed."""
    had_plist = PLIST_PATH.exists()
    removed = _clear_launchd_registration()
    PLIST_PATH.unlink(missing_ok=True)
    return removed or had_plist


def _bootstrap_launchd() -> None:
    subprocess.run(
        ["launchctl", "bootstrap", _launchd_domain(), str(PLIST_PATH)],
        check=True,
        capture_output=True,
        text=True,
    )


def launchd_status() -> str | None:
    """Check launchctl for our agent. Returns status string or None."""
    try:
        r = subprocess.run(
            ["launchctl", "print", _launchd_service_target()],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if r.returncode == 0:
        return r.stdout.strip()
    return None


def _launchd_service_target() -> str:
    return f"gui/{os.getuid()}/{LAUNCHD_LABEL}"


def _launchd_domain() -> str:
    return f"gui/{os.getuid()}"


def _parse_launchd_program(status: str) -> Path | None:
    match = re.search(r"^\s*program\s*=\s*(.+?)\s*$", status, re.MULTILINE)
    if match is None:
        return None
    program = match.group(1).strip().strip('"')
    if program:
        return Path(os.path.expanduser(program))
    return None


def _program_from_plist(plist_path: Path) -> Path | None:
    try:
        with plist_path.open("rb") as handle:
            payload = plistlib.load(handle)
    except (OSError, plistlib.InvalidFileException):
        return None
    if not isinstance(payload, dict):
        return None
    args = payload.get("ProgramArguments")
    if not isinstance(args, list) or not args:
        return None
    first = args[0]
    if not isinstance(first, str):
        return None
    launcher = first.strip()
    if not launcher:
        return None
    return Path(os.path.expanduser(launcher))


def _parse_launchd_exit_status(status: str) -> int | None:
    match = re.search(r"last exit code = (\d+)", status, re.MULTILINE)
    if match is None:
        return None
    return int(match.group(1))


def _parse_launchd_pid(status: str) -> int | None:
    match = re.search(r"^\s*pid = (\d+)\s*$", status, re.MULTILINE)
    if match is None:
        return None
    return int(match.group(1))


def _parse_launchd_state(status: str) -> str | None:
    match = re.search(r"^\s*state = ([^\s]+)\s*$", status, re.MULTILINE)
    if match is None:
        return None
    return match.group(1).strip() or None


def launchd_metadata() -> dict[str, object]:
    """Return structured launchd registration details for the Syke agent."""
    status = launchd_status()
    registered = status is not None
    program_path = _parse_launchd_program(status) if status is not None else None
    if program_path is None:
        program_path = _program_from_plist(PLIST_PATH)
    service_pid = _parse_launchd_pid(status) if status is not None else None
    service_state = _parse_launchd_state(status) if status is not None else None
    plist_exists = PLIST_PATH.exists()
    launcher_exists = program_path.exists() if program_path is not None else None
    stale_reasons: list[str] = []

    if registered and not plist_exists:
        stale_reasons.append(f"plist missing at {PLIST_PATH}")
    if registered and program_path is not None and not launcher_exists:
        stale_reasons.append(f"launcher missing at {program_path}")

    return {
        "registered": registered,
        "status": status,
        "pid": service_pid,
        "state": service_state,
        "last_exit_status": _parse_launchd_exit_status(status) if status is not None else None,
        "program_path": str(program_path) if program_path is not None else None,
        "plist_exists": plist_exists,
        "launcher_exists": launcher_exists,
        "stale": bool(stale_reasons),
        "stale_reasons": stale_reasons,
    }


def daemon_process_state() -> dict[str, object]:
    """Return best-effort process truth for the daemon."""
    running, pid = is_running()
    if running and pid is not None:
        return {"running": True, "pid": pid, "source": "pidfile"}

    if sys.platform == "darwin":
        metadata = launchd_metadata()
        launchd_pid = metadata.get("pid")
        launchd_state = metadata.get("state")
        if (
            metadata.get("registered")
            and not metadata.get("stale")
            and launchd_state == "running"
            and isinstance(launchd_pid, int)
        ):
            try:
                os.kill(launchd_pid, 0)
            except OSError:
                pass
            else:
                return {"running": True, "pid": launchd_pid, "source": "launchd"}

    if sys.platform != "darwin":
        metadata = systemd_metadata()
        systemd_pid = metadata.get("pid")
        active_state = metadata.get("active_state")
        if (
            metadata.get("registered")
            and not metadata.get("stale")
            and active_state == "active"
            and isinstance(systemd_pid, int)
        ):
            try:
                os.kill(systemd_pid, 0)
            except OSError:
                pass
            else:
                return {"running": True, "pid": systemd_pid, "source": "systemd"}

    return {"running": False, "pid": pid, "source": "none"}


def _clear_launchd_registration() -> bool:
    """Best-effort removal of stale or active launchd state for the Syke agent."""
    commands: list[list[str]] = []
    if PLIST_PATH.exists():
        commands.append(["launchctl", "bootout", _launchd_domain(), str(PLIST_PATH)])
    commands.append(["launchctl", "bootout", _launchd_service_target()])
    commands.append(["launchctl", "remove", LAUNCHD_LABEL])
    commands.append(["launchctl", "disable", _launchd_service_target()])

    removed = False
    for cmd in commands:
        try:
            result = subprocess.run(
                cmd,
                check=False,
                capture_output=True,
                text=True,
            )
        except FileNotFoundError:
            return removed
        if result.returncode == 0 and cmd[1] in {"bootout", "remove"}:
            removed = True
    return removed


# --- systemd helpers (Linux) ---


def _systemctl_user(args: list[str], *, timeout: float = 10.0, check: bool = False):
    return subprocess.run(
        ["systemctl", "--user", *args],
        check=check,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def systemd_user_available() -> tuple[bool, str]:
    """Return whether the current shell can talk to the user systemd manager."""
    if shutil.which("systemctl") is None:
        return False, "systemctl not found"
    try:
        result = _systemctl_user(["show-environment"], timeout=5)
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    if result.returncode == 0:
        return True, "systemd user manager available"
    detail = (result.stderr or result.stdout or "systemctl --user is unavailable").strip()
    return False, detail


def generate_systemd_unit(user_id: str, interval: int = DAEMON_INTERVAL) -> str:
    """Generate a user systemd unit for the Syke background service."""
    from syke.runtime.locator import ensure_syke_launcher, resolve_background_syke_runtime

    runtime = resolve_background_syke_runtime()
    launcher_path = ensure_syke_launcher(runtime)
    exec_start = " ".join(
        shlex.quote(part)
        for part in [
            str(launcher_path),
            "--user",
            user_id,
            "daemon",
            "run",
            "--interval",
            str(interval),
        ]
    )
    log_path = str(LOG_PATH)
    return f"""[Unit]
Description=Syke daemon
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart={exec_start}
Restart=always
RestartSec=30
KillSignal=SIGTERM
StandardOutput=append:{log_path}
StandardError=append:{log_path}

[Install]
WantedBy=default.target
"""


def install_systemd_user(user_id: str, interval: int = DAEMON_INTERVAL) -> Path:
    """Write, enable, and start the user systemd service. Returns unit path."""
    available, detail = systemd_user_available()
    if not available:
        raise RuntimeError(
            "Cannot install daemon: systemd user manager is unavailable. "
            f"{detail}. Run `syke daemon run` manually, or enable a user systemd session."
        )

    unit_content = generate_systemd_unit(user_id, interval=interval)
    SYSTEMD_UNIT_PATH.parent.mkdir(parents=True, exist_ok=True)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    SYSTEMD_UNIT_PATH.write_text(unit_content)
    os.chmod(SYSTEMD_UNIT_PATH, 0o600)
    LOG_PATH.touch(exist_ok=True)
    os.chmod(LOG_PATH, 0o600)

    _systemctl_user(["daemon-reload"], check=True)
    _systemctl_user(["enable", "--now", SYSTEMD_SERVICE_NAME], timeout=15, check=True)
    return SYSTEMD_UNIT_PATH


def uninstall_systemd_user() -> bool:
    """Stop and remove the user systemd service. Returns True if something changed."""
    had_unit = SYSTEMD_UNIT_PATH.exists()
    changed = False
    if shutil.which("systemctl") is not None:
        try:
            result = _systemctl_user(["disable", "--now", SYSTEMD_SERVICE_NAME], timeout=15)
            changed = result.returncode == 0
        except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
            pass

    try:
        SYSTEMD_UNIT_PATH.unlink(missing_ok=True)
    except OSError:
        pass

    if shutil.which("systemctl") is not None:
        try:
            _systemctl_user(["daemon-reload"], timeout=10)
        except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
            pass

    return changed or had_unit


def _parse_systemd_properties(status: str) -> dict[str, str]:
    properties: dict[str, str] = {}
    for line in status.splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        properties[key.strip()] = value.strip()
    return properties


def systemd_status() -> str | None:
    """Return `systemctl --user show` output for the Syke service, if registered."""
    if shutil.which("systemctl") is None:
        return None
    try:
        result = _systemctl_user(
            [
                "show",
                SYSTEMD_SERVICE_NAME,
                "--property=LoadState",
                "--property=ActiveState",
                "--property=SubState",
                "--property=MainPID",
                "--property=ExecMainStatus",
                "--property=FragmentPath",
                "--no-pager",
            ],
            timeout=5,
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    status = result.stdout.strip()
    properties = _parse_systemd_properties(status)
    if properties.get("LoadState") == "not-found" and not SYSTEMD_UNIT_PATH.exists():
        return None
    return status


def _program_from_systemd_unit(unit_path: Path) -> Path | None:
    try:
        lines = unit_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in lines:
        if not line.startswith("ExecStart="):
            continue
        command = line.removeprefix("ExecStart=").strip()
        if not command:
            return None
        try:
            tokens = shlex.split(command)
        except ValueError:
            tokens = command.split()
        if not tokens:
            return None
        return Path(os.path.expanduser(tokens[0]))
    return None


def _systemd_int(value: str | None, *, allow_zero: bool = False) -> int | None:
    if value is None:
        return None
    try:
        parsed = int(value)
    except ValueError:
        return None
    minimum = 0 if allow_zero else 1
    return parsed if parsed >= minimum else None


def systemd_metadata() -> dict[str, object]:
    """Return structured user-systemd registration details for the Syke service."""
    status = systemd_status()
    properties = _parse_systemd_properties(status or "")
    fragment_path = properties.get("FragmentPath") or str(SYSTEMD_UNIT_PATH)
    unit_path = Path(fragment_path) if fragment_path not in {"", "n/a"} else SYSTEMD_UNIT_PATH
    unit_exists = unit_path.exists()
    load_state = properties.get("LoadState")
    registered = unit_exists or bool(load_state and load_state != "not-found")
    program_path = _program_from_systemd_unit(unit_path)
    launcher_exists = program_path.exists() if program_path is not None else None
    stale_reasons: list[str] = []

    if registered and not unit_exists:
        stale_reasons.append(f"unit missing at {unit_path}")
    if registered and program_path is not None and not launcher_exists:
        stale_reasons.append(f"launcher missing at {program_path}")

    return {
        "manager": "systemd",
        "registered": registered,
        "status": status,
        "pid": _systemd_int(properties.get("MainPID")),
        "active_state": properties.get("ActiveState"),
        "sub_state": properties.get("SubState"),
        "last_exit_status": _systemd_int(
            properties.get("ExecMainStatus"),
            allow_zero=True,
        ),
        "unit_path": str(unit_path),
        "program_path": str(program_path) if program_path is not None else None,
        "unit_exists": unit_exists,
        "launcher_exists": launcher_exists,
        "stale": bool(stale_reasons),
        "stale_reasons": stale_reasons,
    }


# --- CLI-friendly wrappers (platform-dispatched) ---


def install_and_start(user_id: str, interval: int = DAEMON_INTERVAL) -> None:
    """Install and start the background service for the current platform."""
    if sys.platform == "darwin":
        install_launchd(user_id, interval=interval)
    elif sys.platform == "win32":
        raise RuntimeError(
            "Background service registration is not yet supported on Windows; "
            "run 'syke daemon run' directly."
        )
    else:
        install_systemd_user(user_id, interval=interval)


def stop_and_unload() -> None:
    """Stop and uninstall the daemon."""
    running, pid = is_running()
    if sys.platform == "darwin":
        uninstall_launchd()
    elif sys.platform != "win32":
        uninstall_systemd_user()

    if running and pid is not None:
        if _pid_is_safe_daemon_target(pid):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
            deadline = time.time() + 5.0
            while time.time() < deadline:
                still_running, _ = is_running()
                if not still_running:
                    break
                time.sleep(0.1)

            still_running, current_pid = is_running()
            if (
                still_running
                and current_pid is not None
                and _pid_is_safe_daemon_target(current_pid)
            ):
                try:
                    os.kill(current_pid, getattr(signal, "SIGKILL", signal.SIGTERM))
                except OSError:
                    pass
                deadline = time.time() + 2.0
                while time.time() < deadline:
                    final_running, _ = is_running()
                    if not final_running:
                        break
                    time.sleep(0.1)
        else:
            logger.warning("refusing to signal pid=%s; daemon identity not confirmed", pid)
