"""Pi-based ask implementation."""

from __future__ import annotations

import inspect
import logging
import os
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from uuid_extensions import uuid7

from syke.config import ASK_TIMEOUT, INTERACTIVE_ASK_TIMEOUT
from syke.db import SykeDB
from syke.llm.backends import AskEvent
from syke.llm.pi_client import pi_bash_spill_path_from_event, remove_pi_bash_spills
from syke.source_selection import get_selected_sources

logger = logging.getLogger(__name__)

DEFAULT_ASK_THINKING_LEVEL = "high"


def _resolve_ask_thinking_level(override: str | None = None) -> str:
    """Resolve the thinking level for asks (default 'high'; optional per-ask/config override)."""
    import syke.config as config_module

    valid = getattr(config_module, "THINKING_LEVELS", None)
    if isinstance(override, str) and override.strip():
        candidate = override.strip().lower()
        if not valid or candidate in valid:
            return candidate

    raw = getattr(config_module, "ASK_THINKING_LEVEL", None)
    if not isinstance(raw, str) or not raw.strip():
        raw = os.getenv("SYKE_ASK_THINKING_LEVEL", "").strip()
    level = raw.strip() if isinstance(raw, str) and raw.strip() else DEFAULT_ASK_THINKING_LEVEL
    if valid and level not in valid:
        return DEFAULT_ASK_THINKING_LEVEL
    return level


def _supports_kwarg(fn: Any, name: str) -> bool:
    """Return True if ``fn`` accepts keyword argument ``name`` directly or via ``**kwargs``."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    if name in sig.parameters:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())


def abort_pi_runtime(runtime: Any, *, allow_terminate: bool = False) -> None:
    """Best-effort non-blocking abort of an in-flight Pi runtime prompt.

    Never acquires ``runtime._prompt_lock`` (which ``runtime.prompt()`` holds while running).
    """
    if runtime is None:
        return
    abort_fn = getattr(runtime, "abort", None)
    if callable(abort_fn):
        try:
            if _supports_kwarg(abort_fn, "allow_terminate"):
                abort_fn(allow_terminate=allow_terminate)
            else:
                abort_fn()
            return
        except Exception:
            logger.debug("Pi runtime abort() failed", exc_info=True)

    send_fn = getattr(runtime, "_send", None)
    if callable(send_fn):
        try:
            send_fn({"type": "abort"})
        except Exception:
            logger.debug("Pi RPC abort send failed", exc_info=True)

    if allow_terminate:
        proc = getattr(runtime, "_process", None)
        if proc is not None:
            try:
                if proc.poll() is None:
                    time.sleep(0.25)
                if proc.poll() is None:
                    proc.terminate()
            except Exception:
                logger.debug("Pi process terminate during abort failed", exc_info=True)


def _canonical_ask_metadata(
    *,
    backend: str = "pi",
    cost_usd: float | None = None,
    duration_ms: int | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    cache_read_tokens: int | None = None,
    cache_write_tokens: int | None = None,
    tool_calls: int | None = None,
    num_turns: int | None = None,
    provider: str | None = None,
    model: str | None = None,
    session_id: str | None = None,
    session_file: str | None = None,
    session_name: str | None = None,
    error: str | None = None,
) -> dict[str, object]:
    return {
        "backend": backend,
        "cost_usd": cost_usd,
        "duration_ms": duration_ms,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_write_tokens": cache_write_tokens,
        "tool_calls": tool_calls,
        "num_turns": num_turns,
        "provider": provider,
        "model": model,
        "session_id": session_id,
        "session_file": session_file,
        "session_name": session_name,
        "error": error,
    }


def _translate_pi_event(
    raw_event: dict[str, Any],
    on_event: Callable[[AskEvent], None] | None,
) -> bool:
    """Translate Pi RPC events into Syke AskEvent callbacks.

    Returns True if the callback emitted user-visible text content.
    """
    if on_event is None:
        return False

    emitted_text = False
    event_type = raw_event.get("type")

    if event_type == "message_update":
        inner = raw_event.get("assistantMessageEvent")
        if not isinstance(inner, dict):
            return False
        inner_type = inner.get("type")
        if inner_type == "thinking_delta":
            delta = inner.get("delta")
            if isinstance(delta, str) and delta:
                on_event(AskEvent(type="thinking", content=delta))
        elif inner_type == "text_delta":
            delta = inner.get("delta")
            if isinstance(delta, str) and delta:
                emitted_text = True
                on_event(AskEvent(type="text", content=delta))
        return emitted_text

    if event_type == "tool_execution_start":
        on_event(
            AskEvent(
                type="tool_call",
                content=str(raw_event.get("toolName") or "tool"),
                metadata={"input": raw_event.get("args")},
            )
        )

    return False


def _enrich_ask_metadata(
    metadata: dict[str, object],
    *,
    transport: str,
    transport_details: dict[str, object],
) -> dict[str, object]:
    if transport == "direct" and not transport_details:
        return metadata
    enriched = dict(metadata)
    enriched["transport"] = transport
    enriched.update(transport_details)
    return enriched


def pi_ask(
    db: SykeDB,
    user_id: str,
    question: str,
    **kwargs: object,
) -> tuple[str, dict[str, object]]:
    """Run one foreground Syke attention episode."""
    interactive_thread = bool(kwargs.get("interactive_thread", False))
    default_timeout = (
        min(float(ASK_TIMEOUT), float(INTERACTIVE_ASK_TIMEOUT))
        if interactive_thread
        else float(ASK_TIMEOUT)
    )
    timeout_raw = kwargs.get("timeout")
    timeout = (
        float(timeout_raw)
        if isinstance(timeout_raw, (int, float)) and timeout_raw > 0
        else default_timeout
    )
    on_event_raw = kwargs.get("on_event")
    transport_raw = kwargs.get("transport")
    model_raw = kwargs.get("model")
    model = model_raw if isinstance(model_raw, str) and model_raw else None
    remote_readonly = bool(kwargs.get("remote_readonly", False))
    allow_remember_raw = kwargs.get("allow_remember")
    effective_allow_remember = (
        (not remote_readonly) if allow_remember_raw is None else bool(allow_remember_raw)
    )
    hop_count_raw = kwargs.get("hop_count")
    transport = transport_raw if isinstance(transport_raw, str) and transport_raw else "direct"
    transport_details_raw = kwargs.get("transport_details")
    transport_details = (
        dict(transport_details_raw) if isinstance(transport_details_raw, dict) else {}
    )
    if isinstance(hop_count_raw, int):
        hop_count = hop_count_raw
    elif isinstance(transport_details.get("hop_count"), int):
        hop_count = int(cast(int, transport_details["hop_count"]))
    else:
        hop_count = 0
    visited_raw = kwargs.get("visited_pubkeys")
    visited_pubkeys = (
        [str(p).strip().lower() for p in visited_raw if str(p).strip()]
        if isinstance(visited_raw, (list, tuple))
        else []
    )
    on_event: Callable[[AskEvent], None] | None = None
    if callable(on_event_raw):
        on_event = cast(Callable[[AskEvent], None], on_event_raw)
    cancel_raw = kwargs.get("cancel_event")
    cancel_event = cancel_raw if isinstance(cancel_raw, threading.Event) else None
    on_runtime_ready_raw = kwargs.get("on_runtime_ready")
    on_runtime_ready: Callable[[Any], None] | None = (
        cast(Callable[[Any], None], on_runtime_ready_raw)
        if callable(on_runtime_ready_raw)
        else None
    )
    sender_name_raw = kwargs.get("sender_name")
    sender_name = (
        sender_name_raw.strip()
        if isinstance(sender_name_raw, str) and sender_name_raw.strip()
        else None
    )
    context_id_raw = kwargs.get("context_id")
    context_id = (
        context_id_raw.strip()
        if isinstance(context_id_raw, str) and context_id_raw.strip()
        else None
    )
    session_file_raw = kwargs.get("session_file")
    session_file: Path | None = (
        Path(session_file_raw).expanduser().resolve()
        if isinstance(session_file_raw, (str, Path)) and str(session_file_raw).strip()
        else None
    )
    use_pool = bool(kwargs.get("use_pool", interactive_thread))
    space_id_raw = kwargs.get("space_id")
    space_id = (
        space_id_raw.strip() if isinstance(space_id_raw, str) and space_id_raw.strip() else None
    )
    active_workers_summary = str(kwargs.get("active_workers_summary") or "")
    blocking_budget_ms_raw = kwargs.get("blocking_budget_ms")
    blocking_budget_ms = (
        int(blocking_budget_ms_raw)
        if isinstance(blocking_budget_ms_raw, (int, float)) and blocking_budget_ms_raw > 0
        else (15_000 if interactive_thread else 0)
    )
    wait_workers_default = bool(kwargs.get("wait_workers_default", not interactive_thread))
    extra_deny_paths_raw = kwargs.get("extra_deny_paths")
    extra_deny_paths = (
        [str(p) for p in extra_deny_paths_raw if isinstance(p, str) and p.strip()]
        if isinstance(extra_deny_paths_raw, (list, tuple))
        else None
    )
    home_raw = kwargs.get("home")
    home = home_raw if isinstance(home_raw, Path) else None
    if sender_name:
        transport_details.setdefault("sender_name", sender_name)
    if context_id:
        transport_details.setdefault("context_id", context_id)
        transport_details.setdefault("thread_id", context_id)
    if space_id:
        transport_details.setdefault("space_id", space_id)

    from syke.runtime import start_pi_runtime
    from syke.runtime import workspace as workspace_module
    from syke.runtime.prompt_context import (
        build_foreground_turn_bundle,
        build_prompt,
        format_now_for_prompt,
    )

    workspace_root = workspace_module.WORKSPACE_ROOT
    session_dir = workspace_module.SESSIONS_DIR
    started = time.monotonic()
    run_id = str(uuid7())
    runtime_tmp = session_dir.parent / "runtime" / "tmp"
    pi_bash_spills: set[Path] = set()

    def _canceled_return() -> tuple[str, dict[str, object]]:
        meta = _enrich_ask_metadata(
            _canonical_ask_metadata(
                backend="pi",
                duration_ms=int((time.monotonic() - started) * 1000),
                tool_calls=0,
                num_turns=0,
                error="canceled",
            ),
            transport=transport,
            transport_details=transport_details,
        )
        meta["canceled"] = True
        meta["state"] = "canceled"
        return "Canceled.", meta

    if cancel_event is not None and cancel_event.is_set():
        return _canceled_return()

    from syke import config as syke_config

    if float(getattr(syke_config, "MONTHLY_BUDGET_USD", 0.0) or 0.0) > 0.0:
        from syke.runtime.budget import budget_exceeded_message, monthly_spend_status

        budget_status = monthly_spend_status(session_dir=session_dir)
        if budget_status.get("exceeded") and budget_status.get("enforced"):
            error_text = budget_exceeded_message(budget_status)
            return error_text, _enrich_ask_metadata(
                _canonical_ask_metadata(
                    backend="pi",
                    duration_ms=int((time.monotonic() - started) * 1000),
                    tool_calls=0,
                    num_turns=0,
                    error=error_text,
                ),
                transport=transport,
                transport_details=transport_details,
            )

    if not workspace_root.is_dir():
        error_text = "Workspace not initialized. Run `syke setup`."
        return error_text, _enrich_ask_metadata(
            _canonical_ask_metadata(
                backend="pi",
                duration_ms=int((time.monotonic() - started) * 1000),
                tool_calls=0,
                num_turns=0,
                error=error_text,
            ),
            transport=transport,
            transport_details=transport_details,
        )

    selected_sources = get_selected_sources(user_id)
    streamed_text = False
    external_on_event = on_event

    def _on_raw_event(raw_event: dict[str, Any]) -> None:
        nonlocal external_on_event, streamed_text
        spill = pi_bash_spill_path_from_event(raw_event, runtime_tmp)
        if spill is not None:
            pi_bash_spills.add(spill)
        if cancel_event is not None and cancel_event.is_set():
            return
        try:
            if _translate_pi_event(raw_event, external_on_event):
                streamed_text = True
        except Exception:
            logger.debug("Ask event callback failed", exc_info=True)
            external_on_event = None

    isolated_runtime = None
    pool_lease = None
    per_turn_ipc_token: tuple[Any, str] | None = None
    active_runtime: Any = None
    turn_context_payload: dict[str, Any] | None = None
    done_event = threading.Event()
    cancel_watcher: threading.Thread | None = None
    thinking_override_raw = kwargs.get("thinking_level")
    thinking_override = (
        thinking_override_raw.strip().lower()
        if isinstance(thinking_override_raw, str) and thinking_override_raw.strip()
        else None
    )
    ask_thinking_level = _resolve_ask_thinking_level(thinking_override)
    try:
        now_formatted = format_now_for_prompt(datetime.now())
        if interactive_thread:
            bundle_kwargs: dict[str, Any] = {
                "db": db,
                "user_id": user_id,
                "question": question,
                "now": now_formatted,
                "home": home,
                "session_dir": session_dir,
                "selected_sources": selected_sources,
                "remote_readonly": remote_readonly,
                "hop_count": hop_count,
                "sender_name": sender_name,
                "space_id": space_id,
                "time_limit_s": timeout,
                "active_workers_summary": active_workers_summary,
            }
            if _supports_kwarg(build_foreground_turn_bundle, "allow_remember"):
                bundle_kwargs["allow_remember"] = effective_allow_remember
            bundle = build_foreground_turn_bundle(workspace_root, **bundle_kwargs)
            prompt = str(bundle["user_message"])
            turn_context_payload = {
                "customPrompt": bundle["custom_prompt"],
                "sections": bundle["sections"],
                "spaceId": space_id,
                "threadId": context_id,
                "turnId": run_id,
                "mode": "remote_interactive" if remote_readonly else "foreground",
                "blockingBudgetMs": blocking_budget_ms,
                "waitWorkersDefault": wait_workers_default,
                "allowRemember": effective_allow_remember,
                "askHop": hop_count,
                "askVisited": ",".join(visited_pubkeys) if visited_pubkeys else "",
            }
        else:
            effective_workspace_ro = bool(remote_readonly or use_pool)
            build_prompt_kwargs: dict[str, Any] = {
                "db": db,
                "user_id": user_id,
                "context": "ask",
                "now": now_formatted,
                "selected_sources": selected_sources,
                "session_dir": session_dir,
                "operation_id": run_id,
                "condition": "ordinary",
                "answer_obligation": question,
                "time_limit_s": timeout,
                "remote_readonly": remote_readonly,
                "hop_count": hop_count,
            }
            if home is not None and _supports_kwarg(build_prompt, "home"):
                build_prompt_kwargs["home"] = home
            if sender_name is not None and _supports_kwarg(build_prompt, "sender_name"):
                build_prompt_kwargs["sender_name"] = sender_name
            if _supports_kwarg(build_prompt, "include_live_telemetry"):
                build_prompt_kwargs["include_live_telemetry"] = False
            if _supports_kwarg(build_prompt, "workspace_ro"):
                build_prompt_kwargs["workspace_ro"] = effective_workspace_ro
            if _supports_kwarg(build_prompt, "allow_remember"):
                build_prompt_kwargs["allow_remember"] = effective_allow_remember
            prompt = build_prompt(workspace_root, **build_prompt_kwargs)

        if cancel_event is not None and cancel_event.is_set():
            return _canceled_return()

        # Resolve local_only space deny paths automatically for remote_readonly asks.
        effective_deny_paths = list(extra_deny_paths or [])
        if remote_readonly:
            try:
                from syke.spaces import local_only_deny_paths

                for p in local_only_deny_paths(workspace_root):
                    if p not in effective_deny_paths:
                        effective_deny_paths.append(p)
            except Exception:
                pass

        if use_pool:
            from syke.daemon.ipc import (
                AMBIENT_SANDBOX_SCOPES,
                OWN_DEVICE_REMOTE_SCOPES,
                REMOTE_READONLY_SCOPES,
                get_active_scoped_registry,
                ro_socket_path_for_user,
            )
            from syke.runtime.pool import get_runtime_pools

            pools = get_runtime_pools()
            target_pool = pools.remote_ro if remote_readonly else pools.foreground
            pool_lease = target_pool.acquire(
                workspace_dir=workspace_root,
                session_dir=session_dir,
                model=model,
                thinking_level=ask_thinking_level,
                affinity_key=str(session_file) if session_file else context_id,
                daemon_socket_path=ro_socket_path_for_user(user_id),
                extra_deny_paths=effective_deny_paths or None,
                user_id=user_id,
                timeout=min(timeout, 30.0),
            )
            runtime = pool_lease.runtime

            # Mint a fresh per-turn scoped IPC token (revoked in finally!) so pooled
            # runtimes never leak hop_count / visited_pubkeys / scopes across turns.
            active_registry_info = get_active_scoped_registry(user_id)
            if active_registry_info is not None:
                registry, _ro_sock = active_registry_info
                if remote_readonly:
                    scopes = (
                        OWN_DEVICE_REMOTE_SCOPES
                        if (effective_allow_remember and hop_count <= 1)
                        else REMOTE_READONLY_SCOPES
                    )
                else:
                    scopes = AMBIENT_SANDBOX_SCOPES
                allow_propose = bool(interactive_thread and context_id and hop_count <= 1)
                tok = registry.register(
                    scopes=scopes,
                    hop_count=hop_count,
                    visited_pubkeys=visited_pubkeys if remote_readonly else (),
                    remote_readonly=remote_readonly,
                    allow_runtime_propose=allow_propose,
                    thread_id=context_id if (interactive_thread and context_id) else None,
                )
                per_turn_ipc_token = (registry, tok)
                if turn_context_payload is None:
                    turn_context_payload = {}
                turn_context_payload["ipcToken"] = tok
                turn_context_payload.setdefault("allowRemember", effective_allow_remember)
                turn_context_payload.setdefault("askHop", hop_count)
                turn_context_payload.setdefault(
                    "askVisited", ",".join(visited_pubkeys) if visited_pubkeys else ""
                )
        elif remote_readonly:
            # Isolated full-quality Pi runtime with read-only, zero-internet tool sandbox
            # plus narrow local daemon IPC socket for 1-hop own-device peer asks.
            from syke.daemon.ipc import (
                OWN_DEVICE_REMOTE_SCOPES,
                get_active_scoped_registry,
                ro_socket_path_for_user,
            )
            from syke.llm.pi_client import PiRuntime

            extra_env: dict[str, str] = {}
            if hop_count > 0:
                extra_env["SYKE_ASK_HOP"] = str(hop_count)
            if visited_pubkeys:
                extra_env["SYKE_ASK_VISITED"] = ",".join(visited_pubkeys)
            if effective_allow_remember and hop_count <= 1:
                extra_env["SYKE_ALLOW_REMEMBER"] = "1"
                active_registry_info = get_active_scoped_registry(user_id)
                if active_registry_info is not None:
                    registry, _ro_sock = active_registry_info
                    tok = registry.register(
                        scopes=OWN_DEVICE_REMOTE_SCOPES,
                        hop_count=hop_count,
                        visited_pubkeys=visited_pubkeys,
                        remote_readonly=True,
                        allow_runtime_propose=False,
                        thread_id=context_id if (interactive_thread and context_id) else None,
                    )
                    per_turn_ipc_token = (registry, tok)
                    extra_env["SYKE_IPC_TOKEN"] = tok
            runtime_kwargs: dict[str, Any] = {
                "workspace_dir": workspace_root,
                "session_dir": session_dir,
                "model": model,
                "remote_readonly": True,
                "daemon_socket_path": ro_socket_path_for_user(user_id),
                "extra_env": extra_env,
            }
            if effective_deny_paths and _supports_kwarg(PiRuntime.__init__, "extra_deny_paths"):
                runtime_kwargs["extra_deny_paths"] = effective_deny_paths
            if _supports_kwarg(PiRuntime.__init__, "thinking_level"):
                runtime_kwargs["thinking_level"] = ask_thinking_level
            isolated_runtime = PiRuntime(**runtime_kwargs)
            isolated_runtime.start()
            runtime = isolated_runtime
        else:
            start_kwargs: dict[str, Any] = {
                "workspace_dir": workspace_root,
                "session_dir": session_dir,
                "model": model,
            }
            if _supports_kwarg(start_pi_runtime, "thinking_level"):
                start_kwargs["thinking_level"] = ask_thinking_level
            runtime = start_pi_runtime(**start_kwargs)

        active_runtime = runtime
        if on_runtime_ready is not None:
            try:
                on_runtime_ready(runtime)
            except Exception:
                logger.debug("on_runtime_ready callback failed", exc_info=True)

        if cancel_event is not None:
            if cancel_event.is_set():
                abort_pi_runtime(runtime, allow_terminate=isolated_runtime is not None)
                return _canceled_return()

            def _watch_cancel() -> None:
                while not done_event.is_set():
                    if cancel_event.wait(timeout=0.05):
                        if not done_event.is_set():
                            abort_pi_runtime(
                                runtime,
                                allow_terminate=isolated_runtime is not None,
                            )
                        return

            cancel_watcher = threading.Thread(
                target=_watch_cancel,
                name=f"syke-ask-cancel-{run_id[:8]}",
                daemon=True,
            )
            cancel_watcher.start()

        reuse_existing_session = bool(session_file is not None and session_file.is_file())
        prompt_kwargs: dict[str, Any] = {
            "timeout": timeout,
            "on_event": _on_raw_event,
            "new_session": not reuse_existing_session,
            "session_name": f"syke:thread:{context_id}" if context_id else f"syke:ask:{run_id}",
        }
        if reuse_existing_session and _supports_kwarg(runtime.prompt, "session_file"):
            prompt_kwargs["session_file"] = session_file
        if cancel_event is not None and _supports_kwarg(runtime.prompt, "cancel_event"):
            prompt_kwargs["cancel_event"] = cancel_event
        if _supports_kwarg(runtime.prompt, "thinking_level"):
            prompt_kwargs["thinking_level"] = ask_thinking_level
        if use_pool and _supports_kwarg(runtime.prompt, "restore_thinking"):
            prompt_kwargs["restore_thinking"] = False
        if turn_context_payload is not None and _supports_kwarg(runtime.prompt, "turn_context"):
            prompt_kwargs["turn_context"] = turn_context_payload
        result = runtime.prompt(prompt, **prompt_kwargs)
        if pool_lease is not None and result.session_file:
            pool_lease.set_affinity(result.session_file)
    except Exception as exc:
        if cancel_event is not None and cancel_event.is_set():
            return _canceled_return()
        duration_ms = int((time.monotonic() - started) * 1000)
        logger.exception("Pi ask failed for user %s", user_id)
        error_text = f"Pi ask failed: {exc}"
        return (
            error_text,
            _enrich_ask_metadata(
                _canonical_ask_metadata(
                    backend="pi",
                    duration_ms=duration_ms,
                    tool_calls=0,
                    num_turns=0,
                    error=error_text,
                ),
                transport=transport,
                transport_details=transport_details,
            ),
        )
    finally:
        done_event.set()
        if cancel_watcher is not None:
            cancel_watcher.join(timeout=1.0)
        if active_runtime is not None and on_runtime_ready is not None:
            try:
                on_runtime_ready(None)
            except Exception:
                logger.debug("on_runtime_ready cleanup callback failed", exc_info=True)
        if (
            (
                pool_lease is not None
                or per_turn_ipc_token is not None
                or (turn_context_payload is not None and active_runtime is not isolated_runtime)
            )
            and active_runtime is not None
            and getattr(active_runtime, "_bundled_host_active", False)
            and active_runtime.is_alive
        ):
            try:
                set_turn_context_fn = getattr(active_runtime, "set_turn_context", None)
                if callable(set_turn_context_fn):
                    if _supports_kwarg(set_turn_context_fn, "reset"):
                        set_turn_context_fn({}, reset=True, timeout=2.0)
                    else:
                        set_turn_context_fn({"ipcToken": None}, timeout=2.0)
            except Exception:
                pass
        if per_turn_ipc_token is not None:
            reg, tok = per_turn_ipc_token
            try:
                reg.revoke(tok)
            except Exception:
                pass
        if pool_lease is not None:
            pool_lease.release(discard=not pool_lease.runtime.is_alive)
        if isolated_runtime is not None:
            try:
                isolated_runtime.stop()
            except Exception:
                pass
        remove_pi_bash_spills(pi_bash_spills)

    if cancel_event is not None and cancel_event.is_set():
        return _canceled_return()

    duration_ms = result.duration_ms or int((time.monotonic() - started) * 1000)
    num_turns = result.num_turns if isinstance(result.num_turns, int) else 0
    metadata = _canonical_ask_metadata(
        backend="pi",
        cost_usd=result.cost_usd,
        duration_ms=duration_ms,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
        cache_read_tokens=result.cache_read_tokens,
        cache_write_tokens=result.cache_write_tokens,
        tool_calls=len(result.tool_calls),
        num_turns=num_turns,
        provider=result.provider,
        model=result.response_model,
        session_id=result.session_id,
        session_file=result.session_file,
        session_name=result.session_name,
        error=None,
    )

    if result.ok:
        if external_on_event is not None and not streamed_text and result.output:
            external_on_event(AskEvent(type="text", content=result.output))
        return result.output, _enrich_ask_metadata(
            metadata,
            transport=transport,
            transport_details=transport_details,
        )

    # L43: Preserve partial output if a timed-out ask already produced useful text.
    if result.status == "timeout" and result.output.strip():
        metadata["error"] = result.error or "timeout"
        metadata["truncated"] = True
        return result.output.strip(), _enrich_ask_metadata(
            metadata,
            transport=transport,
            transport_details=transport_details,
        )

    error_message = result.error or "Pi ask failed"
    metadata["error"] = error_message
    return error_message, _enrich_ask_metadata(
        metadata,
        transport=transport,
        transport_details=transport_details,
    )
