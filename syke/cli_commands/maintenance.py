"""Maintenance and utility commands for the Syke CLI."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import click
from rich.table import Table

from syke.cli_support.context import get_db
from syke.cli_support.installers import run_managed_checkout_install
from syke.cli_support.render import console
from syke.config import _is_source_install


@click.command()
@click.option("--days", "-d", default=None, type=int, help="Limit to last N days")
@click.option("--json", "use_json", is_flag=True, help="Output as JSON")
@click.pass_context
def cost(ctx: click.Context, days: int | None, use_json: bool) -> None:
    """Show cumulative LLM cost and token usage from native Pi sessions."""
    from syke.runtime import workspace as workspace_module
    from syke.runtime.budget import monthly_spend_status
    from syke.runtime.pi_sessions import list_sessions, list_sessions_between

    budget = monthly_spend_status(session_dir=workspace_module.SESSIONS_DIR)

    if days is None:
        runs = list_sessions(workspace_module.SESSIONS_DIR, limit=None)
    else:
        now = datetime.now(UTC)
        runs = list_sessions_between(
            workspace_module.SESSIONS_DIR,
            start_at=now - timedelta(days=days),
            end_at=now,
        )

    if not runs:
        if use_json:
            click.echo(
                json.dumps(
                    {
                        "total_runs": 0,
                        "total_cost_usd": 0,
                        "runs": [],
                        "monthly_budget": budget,
                    }
                )
            )
        elif days is not None:
            console.print(f"[dim]No metrics in the last {days} day(s).[/dim]")
        else:
            console.print(
                "[dim]No metrics recorded yet. Run syke memex refresh or syke ask first.[/dim]"
            )
        return

    total_cost = sum(float(run.get("cost_usd", 0) or 0) for run in runs)
    total_input = sum(int(run.get("input_tokens", 0) or 0) for run in runs)
    total_output = sum(int(run.get("output_tokens", 0) or 0) for run in runs)
    total_tokens = total_input + total_output

    by_operation: dict[str, dict[str, int | float]] = {}
    for run in runs:
        operation = run.get("kind", "unknown")
        if operation not in by_operation:
            by_operation[operation] = {"count": 0, "cost_usd": 0.0, "tokens": 0, "errors": 0}
        by_operation[operation]["count"] += 1
        by_operation[operation]["cost_usd"] += float(run.get("cost_usd", 0) or 0)
        by_operation[operation]["tokens"] += int(run.get("input_tokens", 0) or 0) + int(
            run.get("output_tokens", 0) or 0
        )
        if run.get("status") != "completed":
            by_operation[operation]["errors"] += 1

    if use_json:
        click.echo(
            json.dumps(
                {
                    "total_runs": len(runs),
                    "total_cost_usd": round(total_cost, 6),
                    "total_tokens": total_tokens,
                    "input_tokens": total_input,
                    "output_tokens": total_output,
                    "thinking_tokens": 0,
                    "by_operation": by_operation,
                    "monthly_budget": budget,
                },
                indent=2,
            )
        )
        return

    period = f"last {days} day(s)" if days else "all time"
    console.print(f"\n[bold]syke cost[/bold]  [dim]{period}[/dim]\n")
    console.print(
        f"  Total:  [bold]${total_cost:.4f}[/bold]  ·  {total_tokens:,} tokens  ·  {len(runs)} runs"
    )
    if budget.get("enabled"):
        pct = float(budget.get("pct_used") or 0.0)
        cap_color = (
            "red" if budget.get("exceeded") else ("yellow" if budget.get("warning_80") else "green")
        )
        prov_parts = ", ".join(
            f"{k} ${float(v):.2f}" for k, v in (budget.get("by_provider") or {}).items()
        )
        prov_suffix = f" ({prov_parts})" if prov_parts else ""
        console.print(
            f"  Month:  [{cap_color}]${float(budget['spent_usd']):.2f} / "
            f"${float(budget['cap_usd']):.2f} ({pct:.0f}%)[/{cap_color}]"
            f" across all providers{prov_suffix}"
        )
    console.print()

    op_table = Table(title="By Operation")
    op_table.add_column("Operation", style="cyan")
    op_table.add_column("Runs", justify="right")
    op_table.add_column("Cost", justify="right", style="green")
    op_table.add_column("Tokens", justify="right")
    op_table.add_column("Errors", justify="right", style="red")

    for operation in sorted(
        by_operation, key=lambda key: by_operation[key]["cost_usd"], reverse=True
    ):
        data = by_operation[operation]
        err_str = str(data["errors"]) if data["errors"] else ""
        op_table.add_row(
            operation,
            str(data["count"]),
            f"${data['cost_usd']:.4f}",
            f"{data['tokens']:,}",
            err_str,
        )

    console.print(op_table)

    recent = runs[:10]
    if recent:
        console.print("\n[bold]Recent Runs[/bold]")
        for run in recent:
            ts = run.get("started_at", "")[:19].replace("T", " ")
            operation = run.get("kind", "?")
            usd = float(run.get("cost_usd", 0) or 0)
            tokens = int(run.get("input_tokens", 0) or 0) + int(run.get("output_tokens", 0) or 0)
            duration = float(run.get("duration_ms", 0) or 0) / 1000.0
            ok = "[green]✓[/green]" if run.get("status") == "completed" else "[red]✗[/red]"
            console.print(
                f"  {ts}  {ok}  [cyan]{operation}[/cyan]  "
                f"${usd:.4f}  {tokens:,} tok  {duration:.1f}s"
            )
    console.print()


@click.command(short_help="Run one observe + synthesize cycle.")
@click.option(
    "--source",
    "selected_sources",
    multiple=True,
    hidden=True,
    help="Limit sync to specific sources.",
)
@click.option(
    "--start-daemon-after",
    is_flag=True,
    hidden=True,
    help="Enable the background service after this sync completes.",
)
@click.option("--json", "use_json", is_flag=True, help="Output as JSON")
@click.pass_context
def sync(
    ctx: click.Context,
    selected_sources: tuple[str, ...],
    start_daemon_after: bool,
    use_json: bool,
) -> None:
    """Run one synthesis cycle, or start the daemon and let its first cycle run it."""
    from syke.observe.catalog import get_source
    from syke.source_selection import get_selected_sources, set_selected_sources

    user_id = ctx.obj["user"]
    requested_sources = tuple(dict.fromkeys(selected_sources))
    if requested_sources:
        unknown = [source for source in requested_sources if get_source(source) is None]
        if unknown:
            raise click.UsageError(f"Unknown source(s): {', '.join(unknown)}")
        selected_filter = set_selected_sources(user_id, requested_sources)
    else:
        selected_filter = get_selected_sources(user_id)
    effective_sources = tuple(selected_filter or ())

    if start_daemon_after:
        from syke.cli_support.daemon_state import wait_for_daemon_startup
        from syke.daemon.daemon import install_and_start, is_running

        running, _pid = is_running()
        if not running:
            install_and_start(user_id)
        readiness = wait_for_daemon_startup(user_id)
        ipc = readiness.get("ipc") if isinstance(readiness, dict) else {}
        ipc_ok = isinstance(ipc, dict) and bool(ipc.get("ok"))
        daemon_ready = bool(readiness.get("running")) and ipc_ok
        status = "daemon_started" if daemon_ready else "daemon_start_unconfirmed"

        if use_json:
            click.echo(
                json.dumps(
                    {
                        "ok": daemon_ready,
                        "user": user_id,
                        "status": status,
                        "selected_sources": list(effective_sources),
                        "daemon_readiness": readiness,
                    },
                    indent=2,
                )
            )
            if not daemon_ready:
                ctx.exit(1)
        else:
            if daemon_ready:
                console.print(
                    "\n[bold]Daemon started.[/bold] First synthesis will run on its cycle."
                )
            else:
                detail = ipc.get("detail") if isinstance(ipc, dict) else "readiness unknown"
                console.print(f"\n[red]Daemon start unconfirmed: {detail}[/red]")
                ctx.exit(1)
        return

    # Manual sync — no daemon, run synthesis directly
    from syke.llm.backends.pi_synthesis import pi_synthesize

    db = get_db(user_id)
    try:
        result = pi_synthesize(
            db,
            user_id,
            selected_sources=selected_filter,
        )
        status = result.get("status", "unknown")
        if status == "completed":
            from syke.onboarding import mark_first_synthesis_complete

            mark_first_synthesis_complete(user_id)

        if use_json:
            click.echo(
                json.dumps(
                    {
                        "ok": status == "completed",
                        "user": user_id,
                        "status": status,
                        "memex_updated": result.get("memex_updated"),
                        "duration_ms": result.get("duration_ms"),
                        "session_id": result.get("session_id"),
                        "session_file": result.get("session_file"),
                        "num_turns": result.get("num_turns"),
                        "model": result.get("model"),
                        "cost_usd": result.get("cost_usd"),
                        "reason": result.get("reason"),
                        "error": result.get("error"),
                        "selected_sources": list(effective_sources),
                        "next_steps": [
                            "syke memex",
                            "syke trust status --json",
                            "syke setup web --open",
                        ],
                    },
                    indent=2,
                )
            )
            if status != "completed":
                ctx.exit(1)
        elif status == "completed":
            duration_ms = result.get("duration_ms")
            duration = ""
            if isinstance(duration_ms, (int, float)) and duration_ms > 0:
                duration = f" in {duration_ms / 1000:.1f}s"
            memex_state = (
                "MEMEX updated."
                if result.get("memex_updated")
                else "MEMEX unchanged; continue working or record a note when useful."
            )
            console.print(f"\n[bold]Synthesis completed{duration}.[/bold] {memex_state}")
            console.print("[dim]Next: syke memex or keep working.[/dim]")
        elif status == "skipped":
            console.print("[dim]No new events. Already up to date.[/dim]")
        else:
            console.print(f"[red]Synthesis {status}: {result.get('error', 'unknown')}[/red]")
            ctx.exit(1)
    finally:
        db.close()


@click.command("install-current")
@click.option(
    "--installer",
    type=click.Choice(["auto", "uv", "pipx"]),
    default="auto",
    show_default=True,
    help="Managed installer to use for this checkout.",
)
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation prompt")
@click.option(
    "--restart-daemon/--no-restart-daemon",
    default=True,
    show_default=True,
    help="Restart the background service after installing if it is running.",
)
@click.pass_context
def install_current(ctx: click.Context, installer: str, yes: bool, restart_daemon: bool) -> None:
    """Install this checkout into a managed tool env for background-safe local use."""
    if not _is_source_install():
        raise click.ClickException("`syke install-current` only works from a source checkout.")

    run_managed_checkout_install(
        user_id=ctx.obj["user"],
        installer=installer,
        restart_daemon=restart_daemon,
        prompt=not yes,
    )
