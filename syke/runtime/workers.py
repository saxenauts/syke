"""Agent-native background workers & out-of-band JSONL session forking.

Workers are short-lived hands of the same Syke psyche — standard Pi runtimes
running in parallel (`worker_ro`, `worker_untrusted`, or agent-to-agent
`on_peer` sibling Syke asks) so Foreground Presence stays snappy and live.

CRITICAL Pi 0.87.1 invariant:
  Never call `clone` RPC on a live Foreground Pi process (it aborts and
  rebinds the parent session). Instead, `build_forked_worker_session_file()`
  copies the parent JSONL out-of-band, stripping any trailing assistant
  `toolCall` entry that lacks its matching `toolResult`.
"""

from __future__ import annotations

import inspect
import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from uuid_extensions import uuid7

logger = logging.getLogger(__name__)

_MAX_WORKERS_PER_THREAD = 4
_MAX_WORKER_RESULT_PREVIEW_CHARS = 100_000


def _supports_kwarg(fn: Callable[..., Any], name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    if name in sig.parameters:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())


def build_forked_worker_session_file(
    parent_session_file: str | Path | None,
    workers_session_dir: Path,
    *,
    worker_id: str,
) -> Path | None:
    """Create a child Pi v3 JSONL session file out-of-band from ``parent_session_file``.

    Strips any trailing assistant message containing ``toolCall`` blocks without
    matching ``toolResult`` entries so the worker never triggers an upstream
    provider 400 error. Returns ``None`` if the parent file does not exist yet
    (e.g., Turn-0 lazy flush).
    """
    if not parent_session_file:
        return None
    src = Path(parent_session_file).expanduser().resolve()
    if not src.is_file():
        return None

    raw_lines = [
        line
        for line in src.read_text(encoding="utf-8", errors="replace").splitlines()
        if line.strip()
    ]
    if not raw_lines:
        return None

    parsed: list[dict[str, Any]] = []
    for raw in raw_lines:
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            parsed.append(obj)
    if not parsed:
        return None

    # Rewrite header with a fresh session id and parentSession linkage.
    header: dict[str, Any]
    body_start = 0
    if parsed[0].get("type") == "session":
        header = dict(parsed[0])
        header["id"] = f"wrk-{worker_id}"
        header["parentSession"] = str(src)
        body_start = 1
    else:
        header = {
            "type": "session",
            "version": 3,
            "id": f"wrk-{worker_id}",
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "cwd": str(src.parent),
            "parentSession": str(src),
        }

    entries = list(parsed[body_start:])

    # Strip any trailing assistant message(s) that contain dangling toolCall blocks
    # lacking matching toolResult messages.
    while entries:
        last = entries[-1]
        msg = last.get("message") if last.get("type") == "message" else None
        if not isinstance(msg, dict):
            break
        role = msg.get("role")
        if role == "assistant":
            content = msg.get("content")
            has_tool_call = isinstance(content, list) and any(
                isinstance(b, dict) and b.get("type") == "toolCall" for b in content
            )
            if has_tool_call:
                entries.pop()
                continue
        break

    workers_session_dir.mkdir(parents=True, exist_ok=True)
    out_path = workers_session_dir / f"wrk_{worker_id}.jsonl"
    out_lines = [json.dumps(header, ensure_ascii=False)] + [
        json.dumps(entry, ensure_ascii=False) for entry in entries
    ]
    out_path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    return out_path


@dataclass
class WorkerRecord:
    worker_id: str
    thread_id: str | None
    kind: str  # "local" | "fork" | "untrusted" | "peer"
    label: str
    task: str
    target_peer: str | None = None
    space_id: str | None = None
    status: str = "running"  # "running" | "completed" | "failed" | "canceled"
    status_message: str = "Starting…"
    summary: str = ""
    error: str | None = None
    notify: bool = False
    delivered_to_thread: bool = False
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "worker_id": self.worker_id,
            "thread_id": self.thread_id,
            "kind": self.kind,
            "label": self.label,
            "target_peer": self.target_peer,
            "status": self.status,
            "status_message": self.status_message,
            "summary": self.summary,
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class WorkerManager:
    """Tracks and executes daemon-supervised background workers & async peer asks."""

    def __init__(
        self,
        *,
        user_id: str,
        on_update: Callable[[dict[str, Any]], None] | None = None,
        on_complete: Callable[[WorkerRecord], None] | None = None,
        peer_ask_fn: Callable[..., dict[str, Any]] | None = None,
    ) -> None:
        self.user_id = user_id
        self._on_update = on_update
        self._on_complete = on_complete
        self._peer_ask_fn = peer_ask_fn
        self._lock = threading.Lock()
        self._workers: dict[str, WorkerRecord] = {}

    def set_callbacks(
        self,
        *,
        on_update: Callable[[dict[str, Any]], None] | None = None,
        on_complete: Callable[[WorkerRecord], None] | None = None,
        peer_ask_fn: Callable[..., dict[str, Any]] | None = None,
    ) -> None:
        with self._lock:
            if on_update is not None:
                self._on_update = on_update
            if on_complete is not None:
                self._on_complete = on_complete
            if peer_ask_fn is not None:
                self._peer_ask_fn = peer_ask_fn

    def list_for_thread(self, thread_id: str) -> list[dict[str, Any]]:
        with self._lock:
            items = [w.to_public_dict() for w in self._workers.values() if w.thread_id == thread_id]
        items.sort(key=lambda item: float(item.get("created_at") or 0.0))
        return items

    def active_summary_for_thread(
        self,
        thread_id: str,
        *,
        mark_delivered: bool = True,
    ) -> str:
        running_items: list[tuple[str, str, str | None, str, str]] = []
        finished_items: list[tuple[str, str, str | None, str, str, str, str | None, str]] = []
        with self._lock:
            thread_workers = sorted(
                (w for w in self._workers.values() if w.thread_id == thread_id),
                key=lambda w: float(w.created_at),
            )
            for w in thread_workers:
                if w.status == "running":
                    running_items.append(
                        (w.worker_id, w.kind, w.target_peer, w.label, w.status_message)
                    )
                elif w.status in {"completed", "failed"} and not w.delivered_to_thread:
                    finished_items.append(
                        (
                            w.worker_id,
                            w.kind,
                            w.target_peer,
                            w.label,
                            w.status,
                            w.summary,
                            w.error,
                            w.status_message,
                        )
                    )
                    if mark_delivered:
                        w.delivered_to_thread = True
        if not running_items and not finished_items:
            return ""
        lines: list[str] = []
        for worker_id, kind, target_peer, label, status_message in running_items:
            peer_suffix = f" on {target_peer}" if target_peer else ""
            lines.append(f"- {worker_id} ({kind}{peer_suffix}): {label} — {status_message}")
        if finished_items:
            if lines:
                lines.append("")
            lines.append(
                "Recently completed background workers (already shown in thread; "
                "use these findings directly):"
            )
            for (
                worker_id,
                kind,
                target_peer,
                label,
                status,
                summary,
                error,
                status_message,
            ) in finished_items:
                peer_suffix = f" on {target_peer}" if target_peer else ""
                if status == "completed":
                    raw_body = (summary or "").strip() or "(no output)"
                else:
                    raw_body = (error or status_message or "Worker failed").strip()
                if len(raw_body) > _MAX_WORKER_RESULT_PREVIEW_CHARS:
                    body = raw_body[:_MAX_WORKER_RESULT_PREVIEW_CHARS].rstrip() + "… [truncated]"
                else:
                    body = raw_body
                lines.append(f"- {worker_id} ({kind}{peer_suffix}) [{status}]: {label}\n  {body}")
        return "\n".join(lines)

    def cancel_for_thread(self, thread_id: str) -> int:
        count = 0
        with self._lock:
            for w in self._workers.values():
                if w.thread_id == thread_id and w.status == "running":
                    w.cancel_event.set()
                    w.status = "canceled"
                    w.status_message = "Canceled"
                    w.updated_at = time.time()
                    count += 1
        return count

    def stop_all(self) -> None:
        with self._lock:
            for w in self._workers.values():
                if w.status == "running":
                    w.cancel_event.set()

    def _emit_update(self, rec: WorkerRecord) -> None:
        rec.updated_at = time.time()
        cb = self._on_update
        if cb is not None:
            try:
                cb(rec.to_public_dict())
            except Exception:
                logger.debug("Worker update callback failed", exc_info=True)

    def spawn(
        self,
        *,
        task: str,
        thread_id: str | None = None,
        parent_session_file: str | Path | None = None,
        space_id: str | None = None,
        fork: bool = False,
        untrusted: bool = False,
        on_peer: str | None = None,
        wait: bool = False,
        notify: bool = False,
        hop_count: int = 0,
        visited_pubkeys: tuple[str, ...] | list[str] = (),
        worker_depth: int = 0,
        remote_readonly: bool = False,
        timeout: float = 300.0,
    ) -> dict[str, Any]:
        parent_depth = max(0, int(worker_depth or 0))
        if parent_depth >= 1:
            raise PermissionError("Nested background workers are disabled")

        clean_task = str(task or "").strip()
        if not clean_task:
            raise ValueError("spawn_worker requires a non-empty task")

        peer_name = str(on_peer).strip() if isinstance(on_peer, str) and on_peer.strip() else None
        if peer_name and hop_count >= 2:
            raise PermissionError("Nested peer delegation hop limit reached (max 2 hops)")

        from syke import config as syke_config

        if float(getattr(syke_config, "MONTHLY_BUDGET_USD", 0.0) or 0.0) > 0.0:
            from syke.runtime.budget import budget_exceeded_message, monthly_spend_status

            budget_status = monthly_spend_status()
            if budget_status.get("exceeded") and budget_status.get("enforced"):
                raise RuntimeError(budget_exceeded_message(budget_status))

        effective_remote_readonly = bool(remote_readonly)
        effective_untrusted = bool(untrusted or (effective_remote_readonly and not peer_name))
        effective_fork = bool(fork and not effective_untrusted and not effective_remote_readonly)
        effective_parent_session_file = parent_session_file if effective_fork else None
        effective_space_id = (
            str(space_id).strip().lower()
            if isinstance(space_id, str) and space_id.strip()
            else None
        )
        if effective_space_id and (effective_untrusted or effective_remote_readonly):
            try:
                from syke.spaces import load_spaces

                if load_spaces().is_local_only_space(effective_space_id):
                    effective_space_id = None
            except Exception:
                effective_space_id = None

        # Enforce per-thread concurrent worker cap.
        if thread_id:
            with self._lock:
                running_count = sum(
                    1
                    for w in self._workers.values()
                    if w.thread_id == thread_id and w.status == "running"
                )
            if running_count >= _MAX_WORKERS_PER_THREAD:
                raise RuntimeError(
                    f"Thread already has {running_count} running background workers "
                    f"(max {_MAX_WORKERS_PER_THREAD})"
                )

        worker_id = f"wrk_{str(uuid7())[:12]}"
        if peer_name:
            kind = "peer"
            label = f"Asking {peer_name}"
        elif effective_untrusted:
            kind = "untrusted"
            label = "Reading untrusted source"
        elif effective_fork:
            kind = "fork"
            label = clean_task[:56] + ("…" if len(clean_task) > 56 else "")
        else:
            kind = "local"
            label = clean_task[:56] + ("…" if len(clean_task) > 56 else "")

        rec = WorkerRecord(
            worker_id=worker_id,
            thread_id=thread_id,
            kind=kind,
            label=label,
            task=clean_task,
            target_peer=peer_name,
            space_id=effective_space_id,
            notify=bool(notify),
            status="running",
            status_message=f"Asking {peer_name}…" if peer_name else "Working in background…",
        )
        with self._lock:
            self._workers[worker_id] = rec
        self._emit_update(rec)

        done_ev = threading.Event()

        def _run() -> None:
            try:
                if peer_name:
                    self._run_peer_worker(
                        rec,
                        hop_count=hop_count,
                        visited_pubkeys=tuple(visited_pubkeys),
                        timeout=timeout,
                    )
                else:
                    self._run_local_worker(
                        rec,
                        parent_session_file=effective_parent_session_file,
                        space_id=effective_space_id,
                        fork=effective_fork,
                        untrusted=effective_untrusted,
                        parent_worker_depth=parent_depth,
                        remote_readonly=effective_remote_readonly,
                        timeout=timeout,
                    )
            except Exception as exc:
                if not rec.cancel_event.is_set():
                    rec.status = "failed"
                    rec.error = str(exc)
                    rec.status_message = f"Failed: {str(exc)[:120]}"
                    logger.warning("Background worker %s failed: %s", rec.worker_id, exc)
            finally:
                self._emit_update(rec)
                done_ev.set()
                if self._on_complete is not None and not wait:
                    try:
                        self._on_complete(rec)
                    except Exception:
                        logger.debug("Worker completion callback failed", exc_info=True)

        thread = threading.Thread(
            target=_run,
            name=f"syke-{worker_id}",
            daemon=True,
        )
        thread.start()

        if wait:
            done_ev.wait(timeout=max(timeout, 5.0))
            with self._lock:
                rec.delivered_to_thread = True
            return rec.to_public_dict()

        return {
            "ok": True,
            "worker_id": rec.worker_id,
            "kind": rec.kind,
            "target_peer": rec.target_peer,
            "status": "running",
            "message": f"Background worker {rec.worker_id} started.",
        }

    def _run_peer_worker(
        self,
        rec: WorkerRecord,
        *,
        hop_count: int,
        visited_pubkeys: tuple[str, ...],
        timeout: float,
    ) -> None:
        assert rec.target_peer is not None
        wait_s = min(timeout, 300.0)
        if self._peer_ask_fn is not None:
            res = self._peer_ask_fn(
                {
                    "peer_needle": rec.target_peer,
                    "question": rec.task,
                    "wait_s": wait_s,
                    "context_id": rec.thread_id,
                    "hop_count": hop_count,
                    "visited_pubkeys": list(visited_pubkeys),
                }
            )
        else:
            import inspect as _inspect

            from syke.net.ask_remote import send_remote_peer_ask

            call_kwargs: dict[str, Any] = {
                "peer_needle": rec.target_peer,
                "question": rec.task,
                "user_id": self.user_id,
                "wait_s": wait_s,
                "hop_count_override": hop_count,
                "visited_pubkeys": list(visited_pubkeys),
                "allow_ipc_fallback": False,
            }
            if rec.thread_id:
                try:
                    sig = _inspect.signature(send_remote_peer_ask)
                    if "context_id" in sig.parameters or any(
                        p.kind == _inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                    ):
                        call_kwargs["context_id"] = rec.thread_id
                except (TypeError, ValueError):
                    pass
            res = send_remote_peer_ask(**call_kwargs)

        if rec.cancel_event.is_set():
            rec.status = "canceled"
            rec.status_message = "Canceled"
            return

        if not isinstance(res, dict):
            res = {}
        answer = str(res.get("answer") or res.get("text") or "").strip()
        job_status = str(res.get("status") or "").strip().lower()
        if job_status == "canceled":
            rec.status = "canceled"
            rec.status_message = "Canceled"
            return
        if (
            (res.get("error") and not answer)
            or (res.get("ok") is False and not answer)
            or (job_status in {"failed", "expired"} and not answer)
        ):
            rec.status = "failed"
            rec.error = str(
                res.get("error")
                or res.get("status_message")
                or f"Peer ask {job_status or 'failed'}"
            )
            rec.status_message = f"{rec.target_peer}: {rec.error[:100]}"
            return

        rec.status = "completed"
        if answer:
            rec.summary = answer
        elif job_status in {"queued", "working", "claimed"}:
            job_id = str(res.get("job_id") or "").strip()
            suffix = f" (job {job_id})" if job_id else ""
            rec.summary = (
                f"Queued for {rec.target_peer}{suffix} — peer did not reply within {int(wait_s)}s."
            )
        else:
            rec.summary = "(empty response)"
        rec.status_message = f"Checked {rec.target_peer}"

    def _run_local_worker(
        self,
        rec: WorkerRecord,
        *,
        parent_session_file: str | Path | None,
        space_id: str | None,
        fork: bool,
        untrusted: bool,
        timeout: float,
        parent_worker_depth: int = 0,
        remote_readonly: bool = False,
    ) -> None:
        from syke.daemon.ipc import (
            AMBIENT_SANDBOX_SCOPES,
            get_active_scoped_registry,
            ro_socket_path_for_user,
        )
        from syke.runtime.pool import get_runtime_pools
        from syke.runtime.workspace import SESSIONS_DIR, WORKSPACE_ROOT

        effective_untrusted = bool(untrusted or remote_readonly)
        effective_fork = bool(fork and not effective_untrusted)
        child_worker_depth = max(1, int(parent_worker_depth) + 1)
        effective_space_id = (
            (rec.space_id or space_id or "").strip().lower() or None
            if (not effective_untrusted and not remote_readonly)
            else None
        )

        workers_dir = SESSIONS_DIR / "workers"
        child_session: Path | None = None
        if effective_fork and parent_session_file:
            child_session = build_forked_worker_session_file(
                parent_session_file,
                workers_dir,
                worker_id=rec.worker_id,
            )

        extra_deny: list[str] | None = None
        if effective_untrusted:
            try:
                from syke.spaces import local_only_deny_paths

                extra_deny = local_only_deny_paths(WORKSPACE_ROOT) or None
            except Exception:
                extra_deny = None

        space_context_block = ""
        if effective_space_id:
            space_label: str | None = None
            space_memex = ""
            try:
                from syke.runtime.prompt_context import _read_space_memex_section

                space_label, space_memex = _read_space_memex_section(
                    WORKSPACE_ROOT,
                    effective_space_id,
                    allow_local_only=True,
                )
            except Exception:
                space_label, space_memex = None, ""
            title = space_label or effective_space_id
            space_lines = [f"Active Space: {title} (space_id={effective_space_id})"]
            if space_memex:
                space_lines.append(f"\n## Space MEMEX ({title})\n\n{space_memex}")
            space_context_block = "\n".join(space_lines) + "\n\n"

        pools = get_runtime_pools()
        pool = pools.worker_untrusted if effective_untrusted else pools.worker_ro
        worker_prompt = (
            "<worker_directive>\n"
            "You are a background worker of Syke working on behalf of the live conversation. "
            "Do NOT address the user directly or add conversational filler. "
            "Return a concise, grounded, evidence-backed summary (including exact file paths, "
            "memory IDs, or created page paths) for Syke to relay.\n\n"
            f"{space_context_block}"
            f"Task:\n{rec.task}\n"
            "</worker_directive>"
        )

        # For non-untrusted local workers, mint a server-enforced depth>=1 scoped IPC
        # token so the worker can never spawn nested workers even via raw UDS bash calls.
        child_ipc_token: tuple[Any, str] | None = None
        worker_extra_env: dict[str, str] = {"SYKE_WORKER_DEPTH": str(child_worker_depth)}
        turn_context_payload: dict[str, Any] | None = None
        if not effective_untrusted:
            turn_context_payload = {
                "threadId": rec.thread_id,
                "spaceId": effective_space_id,
                "mode": "worker",
            }
            active_registry_info = get_active_scoped_registry(self.user_id)
            if active_registry_info is not None:
                registry, _ro_sock = active_registry_info
                tok = registry.register(
                    scopes=AMBIENT_SANDBOX_SCOPES,
                    hop_count=0,
                    visited_pubkeys=(),
                    worker_depth=child_worker_depth,
                    remote_readonly=False,
                )
                child_ipc_token = (registry, tok)
                worker_extra_env["SYKE_IPC_TOKEN"] = tok
                turn_context_payload["ipcToken"] = tok

        try:
            with pool.acquire(
                workspace_dir=WORKSPACE_ROOT,
                session_dir=workers_dir,
                daemon_socket_path=(
                    None if effective_untrusted else ro_socket_path_for_user(self.user_id)
                ),
                extra_deny_paths=extra_deny,
                extra_env=worker_extra_env,
                user_id=self.user_id,
                timeout=min(timeout, 30.0),
            ) as lease:
                rt = lease.runtime

                def _on_raw(ev: dict[str, Any]) -> None:
                    if ev.get("type") == "tool_execution_start":
                        tname = str(ev.get("toolName") or "tool")
                        rec.status_message = f"Running {tname}…"
                        self._emit_update(rec)

                prompt_kwargs: dict[str, Any] = {
                    "timeout": timeout,
                    "on_event": _on_raw,
                    "new_session": child_session is None,
                    "session_file": child_session,
                    "session_name": f"syke:worker:{rec.worker_id}",
                    "cancel_event": rec.cancel_event,
                    "restore_thinking": False,
                }
                if turn_context_payload is not None and _supports_kwarg(rt.prompt, "turn_context"):
                    prompt_kwargs["turn_context"] = turn_context_payload

                try:
                    result = rt.prompt(worker_prompt, **prompt_kwargs)
                finally:
                    if (
                        turn_context_payload is not None
                        and getattr(rt, "_bundled_host_active", False)
                        and getattr(rt, "is_alive", False)
                    ):
                        set_tc = getattr(rt, "set_turn_context", None)
                        if callable(set_tc):
                            try:
                                if _supports_kwarg(set_tc, "reset"):
                                    set_tc({}, reset=True, timeout=2.0)
                                else:
                                    set_tc({"ipcToken": None}, timeout=2.0)
                            except Exception:
                                pass
        finally:
            if child_ipc_token is not None:
                reg, tok = child_ipc_token
                try:
                    reg.revoke(tok)
                except Exception:
                    pass

        if rec.cancel_event.is_set() or result.status == "canceled":
            rec.status = "canceled"
            rec.status_message = "Canceled"
            return

        if result.ok or (result.status == "timeout" and result.output.strip()):
            rec.status = "completed"
            rec.summary = result.output.strip() or "(no output)"
            rec.status_message = "Done"
        else:
            rec.status = "failed"
            rec.error = result.error or "Worker failed"
            rec.status_message = f"Failed: {rec.error[:100]}"
