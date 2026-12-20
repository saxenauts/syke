"""Ask command for the Syke CLI — local recall + zero-SSH E2EE peer routing (`--on`, `--job`)."""

from __future__ import annotations

import json
import logging as _logging
import signal as _signal
import sys as _sys
from typing import Any

import click

from syke.cli_support.ask_output import JsonlAskEventCoalescer, build_ask_result_payload
from syke.cli_support.context import get_db
from syke.cli_support.exit_codes import (
    EXIT_FAILURE,
    EXIT_PENDING,
    build_error_envelope,
    provider_resolution_exit_code,
)
from syke.llm.backends import AskEvent


def _emit_remote_error(exc, *, command: str, use_json: bool, use_jsonl: bool) -> None:
    if use_json or use_jsonl:
        env = build_error_envelope(
            code=exc.code,
            message=str(exc),
            command=command,
            target_field="--on" if "--on" in command else None,
            allowed_values=exc.allowed_values,
            do_not_do=exc.do_not_do,
            recovery_hint=exc.recovery_hint,
            corrected_command=exc.corrected_command,
            next_actions=(
                [{"intent": "retry", "command": exc.corrected_command, "safety": "auto_allowed"}]
                if exc.corrected_command
                else []
            ),
        )
        _sys.stdout.write(json.dumps(env) + "\n")
        _sys.stdout.flush()
    else:
        _sys.stderr.write(f"Ask failed ({exc.code}): {exc}\n")
        if exc.recovery_hint:
            _sys.stderr.write(f"Hint: {exc.recovery_hint}\n")
        _sys.stderr.flush()
    raise SystemExit(exc.exit_code) from exc


def _render_remote_job(job: dict[str, object], *, use_json: bool, use_jsonl: bool) -> None:
    status = str(job.get("status") or "queued")
    job_id = str(job.get("job_id") or "")
    peer_name = str(job.get("target_name") or "peer")
    question = str(job.get("question") or "")
    answer = str(job.get("answer") or "")
    error = str(job.get("error") or "")
    meta = job.get("metadata") if isinstance(job.get("metadata"), dict) else {}

    if status == "completed":
        payload = {
            "schema": "syke.ask.v1",
            "ok": True,
            "status": "completed",
            "question": question,
            "answer": answer,
            "target_peer": peer_name,
            "job_id": job_id,
            "metadata": meta,
            "error": None,
        }
        if use_json:
            _sys.stdout.write(json.dumps(payload) + "\n")
            _sys.stdout.flush()
        elif use_jsonl:
            _sys.stdout.write(json.dumps({"type": "result", **payload}) + "\n")
            _sys.stdout.flush()
        else:
            _sys.stdout.write(f"{answer}\n")
            _sys.stdout.flush()
            _sys.stderr.write(f"\033[2mpeer: {peer_name} · job: {job_id}\033[0m\n")
            _sys.stderr.flush()
        return

    if status in {"queued", "working", "claimed"}:
        pending_payload = {
            "schema": "syke.ask.v1",
            "ok": True,
            "status": "queued_for_peer_wake" if status == "queued" else "working",
            "job_id": job_id,
            "target_peer": peer_name,
            "data": {
                "job_id": job_id,
                "target_peer": peer_name,
                "question": question,
                "status_message": str(job.get("status_message") or ""),
                "expires_at": job.get("expires_at"),
                "answer": None,
            },
            "error": None,
            "next_actions": [
                {
                    "intent": "check_job_later",
                    "command": f"syke ask --job {job_id} --wait 60 --json",
                    "safety": "auto_allowed",
                },
                {
                    "intent": "read_cached_peer_notes",
                    "command": f"syke peers notes --from {peer_name} --json",
                    "safety": "auto_allowed",
                },
            ],
        }
        if use_json or use_jsonl:
            _sys.stdout.write(json.dumps(pending_payload) + "\n")
            _sys.stdout.flush()
        else:
            _sys.stderr.write(
                f"Queued encrypted ask for {peer_name} (job: {job_id}, status: {status}).\n"
                f"Check later: syke ask --job {job_id} --wait 60\n"
            )
            _sys.stderr.flush()
        raise SystemExit(EXIT_PENDING)

    # failed, expired, or canceled
    fail_msg = error or f"Remote ask {status} on {peer_name}"
    fail_code = "REMOTE_ASK_CANCELED" if status == "canceled" else "REMOTE_ASK_FAILED"
    if use_json or use_jsonl:
        env = build_error_envelope(
            code=fail_code,
            message=fail_msg,
            command=f"syke ask --job {job_id} --json",
            do_not_do="Do NOT fall back to SSH. Inspect peer health or retry via Syke.",
            recovery_hint=f"Check peer liveness with `syke peers ping {peer_name} --json`.",
        )
        _sys.stdout.write(json.dumps(env) + "\n")
        _sys.stdout.flush()
    else:
        _sys.stderr.write(f"Remote ask failed ({peer_name}): {fail_msg}\n")
        _sys.stderr.flush()
    raise SystemExit(EXIT_FAILURE)


@click.command(short_help="Ask a grounded question locally or on a paired peer (zero SSH).")
@click.argument("question", required=False)
@click.option(
    "--on",
    "on_peer",
    default=None,
    help="Target peer machine name (e.g. <peer>), 'auto', or 'local' (default: local)",
)
@click.option(
    "--wait",
    "wait_s",
    default=120.0,
    show_default=True,
    type=float,
    help="Max seconds to wait for a peer answer once awake",
)
@click.option(
    "--ack-timeout",
    "ack_timeout_s",
    default=8.0,
    show_default=True,
    type=float,
    help="Seconds to wait for peer awake ACK before queueing (exit 20)",
)
@click.option(
    "--no-queue",
    is_flag=True,
    help="Fail fast (exit 21) instead of queueing when target peer is asleep",
)
@click.option("--job", "job_id", default=None, help="Check or resume an async remote ask job ID")
@click.option("--jobs", "list_jobs", is_flag=True, help="List active and recent remote ask jobs")
@click.option(
    "--thinking",
    "thinking_level",
    type=click.Choice(
        ("off", "minimal", "low", "medium", "high", "xhigh", "max"),
        case_sensitive=False,
    ),
    default=None,
    help=(
        "Optional reasoning level override "
        "(default: high / [ask] thinking_level; Pi clamps per provider)"
    ),
)
@click.option("--json", "use_json", is_flag=True, help="Output final result as JSON")
@click.option(
    "--jsonl",
    "use_jsonl",
    is_flag=True,
    help="Stream events and the final result as JSONL",
)
@click.option(
    "--verbose",
    "-v",
    "verbose_flag",
    is_flag=True,
    help="Show raw thinking and tool call traces on stderr",
)
@click.pass_context
def ask(
    ctx: click.Context,
    question: str | None,
    on_peer: str | None,
    wait_s: float,
    ack_timeout_s: float,
    no_queue: bool,
    job_id: str | None,
    list_jobs: bool,
    thinking_level: str | None,
    use_json: bool,
    use_jsonl: bool,
    verbose_flag: bool,
) -> None:
    """Ask a grounded question over local Syke memory or any paired peer (zero SSH)."""
    user_id = ctx.obj["user"]

    if use_json and use_jsonl:
        raise click.UsageError("--json and --jsonl are mutually exclusive.")

    # 1. List async remote ask jobs
    if list_jobs:
        from syke.net.ask_remote import RemotePeerError, list_remote_peer_jobs

        try:
            jobs = list_remote_peer_jobs(user_id=user_id, limit=25)
        except RemotePeerError as exc:
            _emit_remote_error(
                exc,
                command="syke ask --jobs",
                use_json=use_json,
                use_jsonl=use_jsonl,
            )
            return
        if use_json or use_jsonl:
            _sys.stdout.write(json.dumps({"ok": True, "jobs": jobs}, indent=2) + "\n")
            _sys.stdout.flush()
            return
        if not jobs:
            click.echo("No remote ask jobs yet.")
            return
        for j in jobs:
            click.echo(
                f"  {j['job_id']}  [{j['status']}]  -> {j.get('target_name') or 'peer'}  "
                f"{str(j.get('question') or '')[:60]}"
            )
        return

    # 2. Resume / poll a specific remote ask job
    if job_id:
        from syke.net.ask_remote import RemotePeerError, wait_for_remote_job

        poll_wait = (
            wait_s
            if ctx.get_parameter_source("wait_s") == click.core.ParameterSource.COMMANDLINE
            else 0.0
        )
        try:
            job = wait_for_remote_job(job_id.strip(), user_id=user_id, wait_s=poll_wait)
        except RemotePeerError as exc:
            _emit_remote_error(
                exc,
                command=f"syke ask --job {job_id}",
                use_json=use_json,
                use_jsonl=use_jsonl,
            )
            return
        _render_remote_job(job, use_json=use_json, use_jsonl=use_jsonl)
        return

    if not question or not question.strip():
        raise click.UsageError('Provide a question (e.g. `syke ask "What am I working on?"`).')

    # 3. Zero-SSH remote peer ask (`--on <peer|auto>`)
    if on_peer and on_peer.strip().lower() != "local":
        from syke.net.ask_remote import RemotePeerError, send_remote_peer_ask

        def _on_peer_status(phase: str, msg: str) -> None:
            if use_jsonl:
                _sys.stdout.write(
                    json.dumps({"type": "status", "phase": phase, "message": msg}) + "\n"
                )
                _sys.stdout.flush()
            elif not use_json:
                _sys.stderr.write(f"\033[2m{msg}\033[0m\n")
                _sys.stderr.flush()

        remote_kwargs: dict[str, Any] = {
            "peer_needle": on_peer,
            "question": question.strip(),
            "user_id": user_id,
            "wait_s": wait_s,
            "ack_timeout_s": ack_timeout_s,
            "queue_if_asleep": not no_queue,
            "on_status": _on_peer_status,
        }
        if thinking_level:
            remote_kwargs["thinking_level"] = thinking_level.lower()
        try:
            try:
                job = send_remote_peer_ask(**remote_kwargs)
            except TypeError:
                if "thinking_level" not in remote_kwargs:
                    raise
                remote_kwargs.pop("thinking_level", None)
                job = send_remote_peer_ask(**remote_kwargs)
        except RemotePeerError as exc:
            _emit_remote_error(
                exc,
                command=f'syke ask --on {on_peer} "{question[:60]}"',
                use_json=use_json,
                use_jsonl=use_jsonl,
            )
            return
        _render_remote_job(job, use_json=use_json, use_jsonl=use_jsonl)
        return

    # 4. Local full-quality Syke ask
    from syke.llm.env import resolve_provider
    from syke.llm.pi_runtime import run_ask

    db = get_db(user_id)
    prev_handler = None
    try:
        try:
            provider = resolve_provider(cli_provider=ctx.obj.get("provider"))
            provider_label = provider.id
        except Exception as exc:
            exit_code = provider_resolution_exit_code(exc)
            provider_label = "unknown"
            if use_json or use_jsonl:
                payload = build_ask_result_payload(
                    question=question,
                    answer=None,
                    provider=provider_label,
                    metadata=None,
                    ok=False,
                    error=str(exc),
                )
                if use_jsonl:
                    _sys.stdout.write(
                        json.dumps(
                            {"type": "status", "phase": "starting", "provider": provider_label}
                        )
                        + "\n"
                    )
                    _sys.stdout.write(
                        json.dumps({"type": "error", "error": str(exc), "provider": provider_label})
                        + "\n"
                    )
                else:
                    _sys.stdout.write(json.dumps(payload) + "\n")
                _sys.stdout.flush()
                raise SystemExit(exit_code) from exc
            _sys.stderr.write(f"Ask failed ({provider_label}): {exc}\n")
            _sys.stderr.flush()
            raise SystemExit(exit_code) from exc

        def _on_sigterm(signum, frame):
            raise SystemExit(143)

        prev_handler = _signal.signal(_signal.SIGTERM, _on_sigterm)

        syke_logger = _logging.getLogger("syke")
        saved_levels = {
            h: h.level
            for h in syke_logger.handlers
            if isinstance(h, _logging.StreamHandler) and not isinstance(h, _logging.FileHandler)
        }
        for h in saved_levels:
            h.setLevel(_logging.CRITICAL)

        is_verbose = bool(verbose_flag or ctx.obj.get("verbose"))
        has_thinking = False
        has_streamed_text = False
        last_status_line: str | None = None

        classify_tool_status = None
        known_peers: dict[str, str] | None = None
        if not (use_json or use_jsonl or is_verbose):
            try:
                from syke.net.sync import _classify_tool_status, _known_paired_peer_names

                classify_tool_status = _classify_tool_status
                known_peers = _known_paired_peer_names()
            except Exception:
                classify_tool_status = None
                known_peers = None

        def _emit_json_line(payload: dict[str, object]) -> None:
            _sys.stdout.write(json.dumps(payload) + "\n")
            _sys.stdout.flush()

        jsonl_coalescer = JsonlAskEventCoalescer(_emit_json_line) if use_jsonl else None
        if use_jsonl:
            _emit_json_line({"type": "status", "phase": "starting", "provider": provider_label})

        def _on_event(event: AskEvent) -> None:
            nonlocal has_thinking, has_streamed_text, last_status_line
            try:
                if use_jsonl:
                    if jsonl_coalescer is not None:
                        jsonl_coalescer.push(event)
                    return
                if use_json:
                    return
                if event.type == "thinking":
                    if is_verbose:
                        if not has_thinking:
                            _sys.stderr.write("\033[2;3m")
                            has_thinking = True
                        _sys.stderr.write(event.content)
                        _sys.stderr.flush()
                    elif not has_streamed_text and last_status_line is None:
                        last_status_line = "Thinking…"
                        _sys.stderr.write("\033[2mThinking…\033[0m\n")
                        _sys.stderr.flush()
                elif event.type == "text":
                    if has_thinking:
                        _sys.stderr.write("\033[0m\n")
                        _sys.stderr.flush()
                        has_thinking = False
                    has_streamed_text = True
                    _sys.stdout.write(event.content)
                    _sys.stdout.flush()
                elif event.type == "tool_call":
                    if is_verbose:
                        if has_thinking:
                            _sys.stderr.write("\033[0m\n")
                            _sys.stderr.flush()
                            has_thinking = False
                        preview = ""
                        inp = event.metadata and event.metadata.get("input")
                        if isinstance(inp, dict):
                            for v in inp.values():
                                if isinstance(v, str) and v:
                                    preview = v[:60]
                                    break
                        tool_name = event.content.removeprefix("mcp__syke__")
                        label = f"  ↳ {tool_name}({preview})"
                        _sys.stderr.write(f"\033[2m{label}\033[0m\n")
                        _sys.stderr.flush()
                    else:
                        inp = (
                            event.metadata.get("input") if isinstance(event.metadata, dict) else {}
                        )
                        tool_name = event.content.removeprefix("mcp__syke__")
                        status_label = (
                            classify_tool_status(tool_name, inp, known_peers=known_peers)
                            if classify_tool_status is not None
                            else "Working…"
                        )
                        if status_label and status_label != last_status_line:
                            last_status_line = status_label
                            _sys.stderr.write(f"\033[2m{status_label}\033[0m\n")
                            _sys.stderr.flush()
            except BrokenPipeError:
                return

        try:
            run_kwargs: dict[str, Any] = {
                "db": db,
                "user_id": user_id,
                "question": question,
                "on_event": _on_event,
            }
            if thinking_level:
                run_kwargs["thinking_level"] = thinking_level.lower()
            answer, cost = run_ask(**run_kwargs)
        except BrokenPipeError:
            raise SystemExit(0) from None
        except Exception as e:
            if jsonl_coalescer is not None:
                jsonl_coalescer.flush()
            if use_json or use_jsonl:
                payload = build_ask_result_payload(
                    question=question,
                    answer=None,
                    provider=provider_label,
                    metadata=None,
                    ok=False,
                    error=str(e),
                )
                if use_jsonl:
                    _emit_json_line({"type": "error", "error": str(e), "provider": provider_label})
                else:
                    _sys.stdout.write(json.dumps(payload) + "\n")
                    _sys.stdout.flush()
                raise SystemExit(1) from e
            _sys.stderr.write(f"\nAsk failed ({provider_label}): {e}\n")
            _sys.stderr.flush()
            raise SystemExit(1) from e
        finally:
            if has_thinking and not (use_json or use_jsonl):
                _sys.stderr.write("\033[0m\n")
                _sys.stderr.flush()
            for h, lvl in saved_levels.items():
                h.setLevel(lvl)

        provider_out = provider_label
        if (
            isinstance(cost, dict)
            and isinstance(cost.get("provider"), str)
            and cost.get("provider")
        ):
            provider_out = cost["provider"]
        backend_error: str | None = None
        if isinstance(cost, dict):
            raw_error = cost.get("error")
            if isinstance(raw_error, str) and raw_error.strip():
                backend_error = raw_error.strip()

        if backend_error is not None:
            if has_streamed_text and not (use_json or use_jsonl):
                _sys.stdout.write("\n")
                _sys.stdout.flush()
            if use_json or use_jsonl:
                payload = build_ask_result_payload(
                    question=question,
                    answer=None,
                    provider=provider_out,
                    metadata=cost,
                    ok=False,
                    error=backend_error,
                )
                if use_jsonl:
                    if jsonl_coalescer is not None:
                        jsonl_coalescer.flush()
                    _emit_json_line(
                        {"type": "error", "error": backend_error, "provider": provider_out}
                    )
                else:
                    _sys.stdout.write(json.dumps(payload) + "\n")
                    _sys.stdout.flush()
                raise SystemExit(1)
            _sys.stderr.write(f"\nAsk failed ({provider_out}): {backend_error}\n")
            _sys.stderr.flush()
            raise SystemExit(1)

        result_payload = build_ask_result_payload(
            question=question,
            answer=answer,
            provider=provider_out,
            metadata=cost if isinstance(cost, dict) else None,
            ok=True,
            error=None,
        )

        if use_json:
            _sys.stdout.write(json.dumps(result_payload) + "\n")
            _sys.stdout.flush()
            return
        if use_jsonl:
            if jsonl_coalescer is not None:
                jsonl_coalescer.flush()
            _emit_json_line({"type": "result", **result_payload})
            return

        if not has_streamed_text and answer and answer.strip():
            _sys.stdout.write(f"\n{answer}\n")
            _sys.stdout.flush()
        elif has_streamed_text:
            _sys.stdout.write("\n")
            _sys.stdout.flush()

        if cost:
            duration_ms = cost.get("duration_ms")
            secs = float(duration_ms) / 1000 if isinstance(duration_ms, (int, float)) else 0.0
            usd_raw = cost.get("cost_usd")
            usd = float(usd_raw) if isinstance(usd_raw, (int, float)) else 0.0
            input_tokens = cost.get("input_tokens")
            output_tokens = cost.get("output_tokens")
            total_tokens = sum(
                token_count
                for token_count in (input_tokens, output_tokens)
                if isinstance(token_count, int)
            )
            tool_calls = cost.get("tool_calls")
            footer = f"\033[2m{provider_label} · {secs:.1f}s · ${usd:.4f} · {total_tokens} tokens"
            if isinstance(tool_calls, int):
                footer += f" · {tool_calls} tools"
            _sys.stderr.write(f"{footer}\033[0m\n")
    finally:
        if prev_handler is not None:
            _signal.signal(_signal.SIGTERM, prev_handler)
        db.close()
