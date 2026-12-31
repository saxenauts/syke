"""Status-style command family for the Syke CLI."""

from __future__ import annotations

import json
import os
import sys
from typing import Any, cast

import click

from syke.cli_support.context import get_db
from syke.cli_support.daemon_state import daemon_payload
from syke.cli_support.doctor import build_doctor_payload, render_doctor_payload
from syke.cli_support.providers import provider_payload
from syke.cli_support.render import (
    console,
    render_daemon_runtime_summary,
    render_section,
    render_setup_line,
)
from syke.config import user_control_dir
from syke.control import receipt_rollup
from syke.onboarding import read_onboarding_state
from syke.source_selection import get_selected_sources


def build_status_payload(db, *, user_id: str, cli_provider: str | None) -> dict[str, object]:
    from syke.daemon.ipc import daemon_ipc_status, daemon_runtime_status
    from syke.metrics import runtime_metrics_status

    memex = db.get_memex(user_id)
    memory_count = int(db.get_graph_stats(user_id)["memories"])
    cycle_count = receipt_rollup(user_control_dir(user_id))["total"]
    selected_sources = get_selected_sources(user_id)
    return {
        "ok": True,
        "user": user_id,
        "initialized": memory_count > 0 or cycle_count > 0,
        "selected_sources": list(selected_sources) if selected_sources is not None else None,
        "selection_mode": "all" if selected_sources is None else "explicit",
        "onboarding": read_onboarding_state(user_id),
        "provider": provider_payload(cli_provider),
        "daemon": daemon_payload(),
        "daemon_runtime": daemon_runtime_status(user_id),
        "cycle_count": cycle_count,
        "memex": {
            "present": bool(memex),
            "created_at": memex.get("created_at") if memex else None,
            "updated_at": (memex.get("updated_at") or memex.get("created_at")) if memex else None,
            "memory_count": memory_count,
        },
        "runtime_signals": {
            "daemon_ipc": daemon_ipc_status(user_id),
            **runtime_metrics_status(user_id),
        },
    }


@click.command(short_help="Show provider, daemon, source, and memex status.")
@click.option("--json", "use_json", is_flag=True, help="Output as JSON")
@click.pass_context
def status(ctx: click.Context, use_json: bool) -> None:
    user_id = ctx.obj["user"]
    db = get_db(user_id)
    try:
        info = build_status_payload(db, user_id=user_id, cli_provider=ctx.obj.get("provider"))
        if use_json:
            click.echo(json.dumps(info, indent=2))
            return

        console.print(f"\n[bold]syke trust status[/bold]  [dim]{user_id}[/dim]")
        prov = cast(dict[str, object], info["provider"])
        if prov.get("configured"):
            console.print(
                f"  provider: {prov['id']}  {prov.get('model', '')}  "
                f"[dim]{prov.get('auth_source', '')} · {prov.get('source', '')}[/dim]"
            )
        else:
            error = prov.get("error") or "not configured"
            console.print(f"  [yellow]provider: {error}[/yellow]")
        daemon = cast(dict[str, object], info.get("daemon") or {})
        daemon_runtime = cast(dict[str, object], info.get("daemon_runtime") or {})
        if daemon.get("running") or daemon_runtime.get("reachable"):
            render_daemon_runtime_summary(
                daemon_runtime,
                indent="  ",
                configured_provider=cast(dict[str, object], info["provider"]),
                show_unavailable=True,
            )
        runtime_signals = cast(dict[str, object], info.get("runtime_signals") or {})
        session_history = cast(dict[str, object], runtime_signals.get("session_history") or {})
        daemon_ipc = cast(dict[str, object], runtime_signals.get("daemon_ipc") or {})

        signals: list[tuple[str, str]] = []
        if session_history and not session_history.get("ok", True):
            signals.append(("native session history", str(session_history.get("detail", ""))))
        if daemon_ipc and not daemon_ipc.get("ok", True):
            signals.append(("daemon IPC", str(daemon_ipc.get("detail", ""))))

        if signals:
            render_section("Runtime")
            for name, detail in signals:
                suffix = f"  [dim]{detail}[/dim]" if detail else ""
                console.print(f"  [red]✗[/red] {name}{suffix}")

        render_section("Sources")
        selected_sources = info.get("selected_sources")
        if isinstance(selected_sources, list):
            if selected_sources:
                render_setup_line("selection", ", ".join(str(s) for s in selected_sources))
            else:
                render_setup_line("selection", "none selected")
        else:
            render_setup_line("selection", "all detected sources")
        onboarding = info.get("onboarding")
        if isinstance(onboarding, dict):
            status_text = str(onboarding.get("status") or "unknown")
            est = onboarding.get("estimated_minutes")
            detail = f"~{est} minutes" if isinstance(est, int) else None
            render_setup_line("onboarding", status_text, detail=detail)

        render_section("Data")
        if not info["initialized"]:
            render_setup_line("data", "none yet", detail="run syke setup")
            return

        console.print(f"  {info['cycle_count']} cycles")

        render_section("Memex")
        memex = cast(dict[str, object], info["memex"])
        if memex["present"]:
            mem_count = memex["memory_count"]
            updated = memex.get("updated_at") or memex.get("created_at") or "unknown"
            console.print(f"  [green]✓[/green] memex  {mem_count} memories  [dim]{updated}[/dim]")
        else:
            console.print(
                "  [dim]✗ memex  not yet built — run syke setup or syke memex refresh[/dim]"
            )
    finally:
        db.close()


def _build_memex_peer_payload(
    peer_name: str,
    *,
    user_id: str,
    allow_ipc_fallback: bool = True,
) -> dict[str, Any]:
    from syke.net import ask_remote
    from syke.net.ask_remote import RemotePeerError, resolve_peer_target
    from syke.net.peer_state import PeerStateDB

    if allow_ipc_fallback and ask_remote._network_dir_denied():
        remote_err_cls: type[BaseException] | None = None
        try:
            import syke.daemon.ipc as daemon_ipc_mod
            from syke.daemon.ipc import (
                DaemonIpcProtocolError,
                DaemonIpcUnavailable,
                daemon_memex_peer,
            )

            cand = getattr(daemon_ipc_mod, "DaemonIpcRemoteError", None)
            if isinstance(cand, type) and issubclass(cand, BaseException):
                remote_err_cls = cand

            res = daemon_memex_peer(user_id, peer_needle=peer_name)
        except Exception as exc:
            if remote_err_cls is not None and isinstance(exc, remote_err_cls):
                raise RemotePeerError(
                    code="DAEMON_REJECTED",
                    message=str(exc) or f"Daemon rejected peer memex for {peer_name!r}.",
                    exit_code=1,
                ) from exc
            if isinstance(
                exc, (ImportError, DaemonIpcUnavailable, DaemonIpcProtocolError, OSError)
            ):
                raise RemotePeerError(
                    code="DAEMON_UNAVAILABLE",
                    message=f"Could not reach local Syke daemon to read peer memex: {exc}",
                    exit_code=4,
                    do_not_do="Do NOT fall back to SSH.",
                    recovery_hint="Ensure `syke setup daemon` is running on this machine.",
                ) from exc
            raise
        if isinstance(res, dict) and isinstance(res.get("_peer_error"), dict):
            ask_remote._raise_from_ipc_peer_error(res["_peer_error"])
        if isinstance(res, dict) and res.get("ok") is False:
            err = res.get("error")
            if isinstance(err, dict):
                ask_remote._raise_from_ipc_peer_error(err)
            raise RemotePeerError(
                code="PEER_NOT_FOUND",
                message=str(err or f"Peer not found: {peer_name}"),
                exit_code=2,
            )
        if not isinstance(res, dict):
            raise RemotePeerError(
                code="DAEMON_UNAVAILABLE",
                message="Invalid peer memex payload from local Syke daemon.",
                exit_code=4,
            )
        peer_obj = res.get("peer") if isinstance(res.get("peer"), dict) else {}
        resolved_name = str(peer_obj.get("name") or peer_name)
        notes = res.get("notes") if isinstance(res.get("notes"), list) else []
        next_actions = (
            res.get("next_actions")
            if isinstance(res.get("next_actions"), list)
            else [
                f'syke ask --on {resolved_name} "<question>" --json',
                f"syke peers ping {resolved_name} --json",
            ]
        )
        return {
            "ok": True,
            "peer": peer_obj,
            "notes": notes,
            "next_actions": next_actions,
        }

    target = resolve_peer_target(peer_name, require_ask_capability=False)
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


@click.group(
    invoke_without_command=True,
    short_help="Read local MEMEX.md (or --peer <name>), refresh synthesis, open timeline.",
)
@click.option(
    "--peer",
    "peer_name",
    default=None,
    help="Read a paired peer's cached scope & notes (zero SSH)",
)
@click.option("--json", "use_json", is_flag=True, help="Output as JSON")
@click.pass_context
def memex(ctx: click.Context, peer_name: str | None, use_json: bool) -> None:
    """Read local MEMEX.md, a paired peer's cached notes, or refresh / timeline / trends."""
    if ctx.invoked_subcommand is not None:
        return

    if peer_name:
        from syke.cli_support.exit_codes import build_error_envelope
        from syke.net.ask_remote import RemotePeerError

        user_id = ctx.obj["user"]
        try:
            payload = _build_memex_peer_payload(peer_name, user_id=user_id)
        except RemotePeerError as exc:
            if use_json:
                env = build_error_envelope(
                    command=f"syke memex --peer {peer_name} --json",
                    code=exc.code,
                    message=str(exc),
                    allowed_values=exc.allowed_values,
                    do_not_do=exc.do_not_do,
                    recovery_hint=(
                        exc.recovery_hint or "Run `syke peers --json` to list known paired peers."
                    ),
                    corrected_command=exc.corrected_command or "syke peers --json",
                )
                click.echo(json.dumps(env, indent=2))
            else:
                console.print(f"[red]Peer error:[/red] {exc}")
            ctx.exit(exc.exit_code or 2)
            return

        if use_json:
            click.echo(json.dumps(payload, indent=2))
            return
        peer_obj = payload.get("peer") if isinstance(payload.get("peer"), dict) else {}
        pname = str(peer_obj.get("name") or peer_name)
        pos = str(peer_obj.get("os") or "unknown")
        notes = payload.get("notes") if isinstance(payload.get("notes"), list) else []
        console.print(f"\n[bold]{pname}[/bold] ({pos}) — cached peer view (zero SSH)")
        projects = peer_obj.get("active_projects")
        if isinstance(projects, list) and projects:
            console.print(f"  Active projects: {', '.join(str(p) for p in projects)}")
        if not notes:
            console.print("  [dim]No peer mirror or notes cached yet from this machine.[/dim]")
        else:
            snapshots = [
                n for n in notes if str(n.get("topic") or "").lower() in {"memex", "synthesis"}
            ]
            milestones = [
                n for n in notes if str(n.get("topic") or "").lower() not in {"memex", "synthesis"}
            ]
            if snapshots:
                console.print("\n[bold]Peer MEMEX:[/bold]")
                console.print(str(snapshots[0].get("summary") or "").strip())
            if milestones:
                console.print(f"\n  Shared notes ({len(milestones)}):")
                for n in milestones[:10]:
                    topic = f"[{n.get('topic')}] " if n.get("topic") else ""
                    console.print(f"    • {topic}{n.get('summary')}")
        console.print(f'\n[dim]For deeper questions: syke ask --on {pname} "<question>"[/dim]\n')
        return

    from syke.memory.memex import get_memex_for_injection

    user_id = ctx.obj["user"]
    db = get_db(user_id)
    try:
        content = get_memex_for_injection(db, user_id)
        if not content:
            if use_json:
                click.echo(json.dumps({"memex": None, "user": user_id}))
            else:
                console.print("[dim]No memex yet. Run: syke setup[/dim]")
            return
        if use_json:
            click.echo(json.dumps({"memex": content, "user": user_id}))
        else:
            click.echo(content)
    finally:
        db.close()


@click.command(short_help="Inspect self-observation and memory trends.")
@click.option("--json", "use_json", is_flag=True, help="Output as JSON")
@click.option("--watch", is_flag=True, help="Live refresh every 30 seconds")
@click.option("--days", "-d", default=7, help="Trend window in days (default: 7)")
@click.pass_context
def observe(ctx: click.Context, use_json: bool, watch: bool, days: int) -> None:
    from syke.health import format_observe, full_observe

    if use_json and watch:
        raise click.UsageError("--json and --watch are mutually exclusive.")

    user_id = ctx.obj["user"]
    db = get_db(user_id)
    try:
        if watch:
            import time

            try:
                while True:
                    click.clear()
                    data = full_observe(db, user_id, days=days)
                    output = format_observe(data)
                    console.print(output)
                    console.print("\n[dim]Refreshing every 30s — Ctrl+C to stop[/dim]")
                    time.sleep(30)
            except KeyboardInterrupt:
                console.print("\n[dim]Stopped.[/dim]")
        else:
            data = full_observe(db, user_id, days=days)
            if use_json:
                click.echo(json.dumps(data, indent=2, default=str))
            else:
                output = format_observe(data)
                console.print(output)
    finally:
        db.close()


@click.command(
    short_help="Verify auth, runtime, DB, daemon, skills, hooks, mesh, and memex health."
)
@click.option(
    "--skills",
    is_flag=True,
    help="Audit only agent skills and harness hooks (AGY/Claude/Codex)",
)
@click.option(
    "--fix",
    is_flag=True,
    help="Auto-repair stale skills, harness hooks, and adapters before verifying",
)
@click.option("--json", "use_json", is_flag=True, help="Output as JSON")
@click.pass_context
def doctor(ctx: click.Context, skills: bool, fix: bool, use_json: bool) -> None:
    if skills:
        from syke.distribution.context_files import _get_skill_content, install_skill
        from syke.distribution.hooks import audit_skills_and_hooks, install_harness_integrations

        skill_content = _get_skill_content()
        repaired: list[str] = []
        if fix:
            repaired.extend(str(p) for p in install_skill())
            repaired.extend(str(p) for p in install_harness_integrations(skill_content))

        audit = audit_skills_and_hooks(skill_content)
        if fix:
            audit["repaired"] = repaired
        if use_json:
            click.echo(json.dumps(audit, indent=2))
        else:
            console.print(
                f"[bold]Syke Skills & Hooks Audit[/bold] "
                f"[dim](canonical SKILL.md sha256 {audit['expected_skill_sha']})[/dim]"
            )
            if repaired:
                console.print(f"[green]✓[/green] Repaired/updated {len(repaired)} file(s).")
            for check in audit["checks"]:
                mark = "[green]✓[/green]" if check["ok"] else "[red]✗[/red]"
                console.print(f"  {mark} {check['name']}: [dim]{check['detail']}[/dim]")
            if not audit["checks"]:
                console.print("  [dim]No supported harness directories detected.[/dim]")
        if not audit.get("ok", False):
            ctx.exit(1)
        return

    repaired_all: list[str] = []
    if fix:
        import logging

        from syke.distribution.context_files import _get_skill_content, install_skill
        from syke.distribution.hooks import install_harness_integrations
        from syke.observe.bootstrap import ensure_adapters
        from syke.runtime.workspace import WORKSPACE_ROOT

        quiet_loggers = [
            logging.getLogger("syke.observe"),
            logging.getLogger("syke.distribution"),
        ]
        prev_levels = [lg.level for lg in quiet_loggers]
        if use_json:
            for lg in quiet_loggers:
                lg.setLevel(logging.WARNING)
        try:
            try:
                WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)
                for res in ensure_adapters(WORKSPACE_ROOT):
                    if res.status == "installed":
                        repaired_all.append(f"adapter:{res.source}")
            except Exception:
                pass
            try:
                skill_content = _get_skill_content()
                repaired_all.extend(str(p) for p in install_skill())
                repaired_all.extend(str(p) for p in install_harness_integrations(skill_content))
            except Exception:
                pass
        finally:
            if use_json:
                for lg, prev in zip(quiet_loggers, prev_levels, strict=True):
                    lg.setLevel(prev)

    from syke.cli_commands.share import _is_agent_environment

    verify_filesystem = (
        not use_json
        and sys.stdin.isatty()
        and not _is_agent_environment()
        and not os.environ.get("SSH_CONNECTION")
        and not os.environ.get("SSH_TTY")
    )
    payload = build_doctor_payload(
        ctx,
        verify_filesystem=verify_filesystem,
    )
    if fix:
        payload["repaired"] = repaired_all
    if use_json:
        click.echo(json.dumps(payload, indent=2))
    else:
        if repaired_all:
            console.print(f"[green]✓[/green] Repaired/updated {len(repaired_all)} item(s).\n")
        render_doctor_payload(payload)
    if not payload.get("ok", False):
        ctx.exit(1)


@click.command(short_help="Install adapter markdowns for all known harnesses.")
@click.pass_context
def connect(ctx: click.Context) -> None:
    from syke.observe.bootstrap import ensure_adapters
    from syke.runtime.workspace import WORKSPACE_ROOT

    WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)
    results = ensure_adapters(WORKSPACE_ROOT)
    for r in results:
        if r.status == "installed":
            console.print(f"[green]\u2713[/green] {r.source}: installed ({r.detail})")
        elif r.status == "existing":
            console.print(f"[dim]\u2713 {r.source}: already present[/dim]")
        else:
            console.print(f"[yellow]- {r.source}: {r.status} ({r.detail})[/yellow]")


def _attach_memex_subcommands() -> None:
    from syke.cli_commands.maintenance import sync
    from syke.cli_commands.web import web

    memex.add_command(sync, name="refresh")
    memex.add_command(web, name="timeline")
    memex.add_command(observe, name="trends")


_attach_memex_subcommands()
