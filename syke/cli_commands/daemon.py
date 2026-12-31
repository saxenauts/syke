"""Daemon command family for the Syke CLI."""

from __future__ import annotations

import json
import subprocess
import sys
from collections import deque
from typing import cast

import click

from syke import __version__
from syke.cli_support import daemon_state
from syke.cli_support.installers import detect_install_method
from syke.cli_support.render import console
from syke.config import DAEMON_INTERVAL


def _compact_timestamp(raw: object) -> str:
    """Render stored ISO timestamps without dropping timezone meaning."""
    if not isinstance(raw, str) or not raw:
        return ""
    if raw.endswith("+00:00") or raw.endswith("Z"):
        return raw[:19].replace("T", " ") + " UTC"
    if len(raw) >= 25 and raw[-6] in {"+", "-"}:
        return raw[:19].replace("T", " ") + f" UTC{raw[-6:]}"
    return raw[:19].replace("T", " ")


@click.group()
@click.pass_context
def daemon(ctx: click.Context) -> None:
    """Background service daemon (start, stop, status, logs)."""
    pass


@daemon.command("start")
@click.option(
    "--interval",
    type=int,
    default=DAEMON_INTERVAL,
    show_default=True,
    help="Sync interval in seconds (config daemon.interval)",
)
@click.pass_context
def daemon_start(ctx: click.Context, interval: int) -> None:
    from syke.cli_support.exit_codes import SykeRuntimeException
    from syke.daemon.daemon import daemon_process_state, install_and_start

    user_id = ctx.obj["user"]
    process = daemon_process_state()
    running = bool(process.get("running"))
    pid = process.get("pid")
    if running:
        console.print(f"[yellow]Daemon already running (PID {pid})[/yellow]")
        return
    console.print(f"[bold]syke daemon start[/bold]  [dim]{user_id}[/dim]")
    console.print(f"  Sync interval: {interval}s ({interval // 60} minutes)")

    filesystem_access: dict[str, object] | None = None
    if sys.platform == "darwin":
        from syke.runtime.macos_filesystem_access import run_macos_filesystem_access_check

        console.print("  Checking Desktop, Documents, and Downloads access...")
        filesystem_access = run_macos_filesystem_access_check(user_id)

    install_and_start(user_id, interval)
    readiness = daemon_state.wait_for_daemon_startup(user_id)
    ipc = cast(dict[str, object], readiness["ipc"])
    if readiness.get("running") and ipc.get("ok"):
        console.print(
            "[green]✓[/green] Background service started. "
            f"Sync runs every {interval // 60} minutes."
        )
        if filesystem_access is not None:
            if filesystem_access.get("ok"):
                console.print("[green]✓[/green] Protected-folder access verified.")
            else:
                detail = filesystem_access.get("detail") or "protected-folder access is blocked"
                console.print(f"[yellow]Protected-folder access incomplete:[/yellow] {detail}")
        console.print("  Check status: syke daemon status")
        console.print("  View logs:    syke daemon logs")
        return

    if readiness.get("running"):
        console.print("[yellow]Daemon process started, but warm ask is not ready yet.[/yellow]")
        console.print(f"  IPC: {ipc.get('detail')}")
        raise SykeRuntimeException("Daemon started but warm ask is not ready yet.")

    if readiness.get("registered"):
        console.print(
            "[yellow]Daemon service is registered, but no live background process "
            "is running.[/yellow]"
        )
        console.print("  No daemon IPC/runtime is available until the service starts successfully.")
        console.print("  Check status: syke daemon status")
        console.print("  View logs:    syke daemon logs")
        raise SykeRuntimeException(
            "Daemon registration does not provide a live background process."
        )

    console.print("[yellow]Daemon startup did not bring a live background process up.[/yellow]")
    console.print("  Check status: syke daemon status")
    console.print("  View logs:    syke daemon logs")
    raise SykeRuntimeException("Daemon not running and no startup registration found.")


@daemon.command("stop")
@click.pass_context
def daemon_stop(ctx: click.Context) -> None:
    from syke.cli_support.exit_codes import SykeRuntimeException
    from syke.daemon.daemon import (
        daemon_process_state,
        launchd_metadata,
        stop_and_unload,
        systemd_metadata,
    )

    user_id = ctx.obj["user"]
    process = daemon_process_state()
    running = bool(process.get("running"))
    pid = process.get("pid")
    if sys.platform == "darwin":
        registered = bool(launchd_metadata().get("registered"))
    elif sys.platform == "win32":
        registered = False
    else:
        registered = bool(systemd_metadata().get("registered"))

    if not running and not registered:
        console.print("[dim]Daemon not running[/dim]")
        return

    if running and pid is not None:
        console.print(f"[bold]Stopping daemon[/bold] (PID {pid})")
    else:
        console.print("[bold]Removing daemon registration[/bold]")
    stop_and_unload()
    snapshot = daemon_state.wait_for_daemon_shutdown(user_id)

    if snapshot.get("running") or snapshot.get("registered"):
        detail = f"running={snapshot.get('running')}"
        if snapshot.get("pid") is not None:
            detail += f", pid={snapshot.get('pid')}"
        detail += f", registered={snapshot.get('registered')}"
        console.print(f"[yellow]Daemon stop is incomplete.[/yellow] {detail}")
        raise SykeRuntimeException("Daemon stop did not complete cleanly.")

    console.print("[green]✓[/green] Daemon stopped.")


@daemon.command("restart")
@click.option(
    "--interval",
    type=int,
    default=DAEMON_INTERVAL,
    show_default=True,
    help="Sync interval in seconds (used when starting a non-registered daemon)",
)
@click.option("--json", "use_json", is_flag=True, help="Output as JSON")
@click.pass_context
def daemon_restart(ctx: click.Context, interval: int, use_json: bool) -> None:
    """Restart the background Syke service without breaking custom launchd wrappers."""
    import os

    from syke.cli_support.exit_codes import SykeRuntimeException
    from syke.daemon.daemon import (
        LAUNCHD_LABEL,
        daemon_process_state,
        install_and_start,
        launchd_metadata,
        stop_and_unload,
    )

    user_id = ctx.obj["user"]
    method = "stop_start"

    if sys.platform == "darwin" and bool(launchd_metadata().get("registered")):
        uid = os.getuid()
        kick = subprocess.run(
            ["launchctl", "kickstart", "-k", f"gui/{uid}/{LAUNCHD_LABEL}"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if kick.returncode == 0:
            method = "launchctl_kickstart"
        else:
            stop_and_unload()
            daemon_state.wait_for_daemon_shutdown(user_id)
            install_and_start(user_id, interval)
    else:
        process = daemon_process_state()
        if process.get("running"):
            stop_and_unload()
            daemon_state.wait_for_daemon_shutdown(user_id)
        install_and_start(user_id, interval)

    readiness = daemon_state.wait_for_daemon_startup(user_id)
    ipc = cast(dict[str, object], readiness.get("ipc") or {})
    ok = bool(readiness.get("running")) and bool(ipc.get("ok"))

    if use_json:
        click.echo(
            json.dumps(
                {
                    "ok": ok,
                    "user": user_id,
                    "method": method,
                    "pid": readiness.get("pid"),
                    "running": bool(readiness.get("running")),
                    "ipc": ipc,
                },
                indent=2,
            )
        )
        if not ok:
            ctx.exit(1)
        return

    if ok:
        console.print(
            f"[green]✓[/green] Daemon restarted (PID {readiness.get('pid')}, method: {method})."
        )
        return

    detail = ipc.get("detail") or "daemon did not reach warm readiness"
    console.print(f"[yellow]Daemon restart incomplete:[/yellow] {detail}")
    raise SykeRuntimeException(f"Daemon restart incomplete: {detail}")


@daemon.command("status")
@click.option("--json", "use_json", is_flag=True, help="Output as JSON")
@click.pass_context
def daemon_status_cmd(ctx: click.Context, use_json: bool) -> None:
    from syke.config import user_control_dir
    from syke.control import list_receipts
    from syke.daemon.daemon import LOG_PATH
    from syke.daemon.ipc import daemon_runtime_status
    from syke.runtime import workspace as workspace_module
    from syke.runtime.locator import (
        SYKE_BIN,
        describe_runtime_target,
        resolve_background_syke_runtime,
        resolve_syke_runtime,
    )
    from syke.runtime.pi_sessions import list_sessions
    from syke.source_selection import get_selected_sources

    user_id = ctx.obj["user"]
    selected_sources = get_selected_sources(user_id)
    selection_mode = "all" if selected_sources is None else "explicit"
    daemon_info = daemon_state.daemon_payload()
    service = cast(dict[str, object], daemon_info.get("service") or {})
    running = bool(daemon_info.get("running"))
    pid = daemon_info.get("pid")
    persistence = cast(dict[str, object], daemon_info.get("persistence") or {})
    warm_runtime = daemon_runtime_status(user_id)

    last_run_payload: dict[str, object] | None = None
    try:
        receipts = list_receipts(user_control_dir(user_id), limit=1)
        recent_sessions = [] if receipts else list_sessions(workspace_module.SESSIONS_DIR, limit=1)
        last = receipts[0] if receipts else (recent_sessions[0] if recent_sessions else None)
        if last:
            status = last.get("status")
            last_run_payload = {
                "completed_at": last.get("completed_at") or last.get("started_at"),
                "success": status == "completed",
                "status": status,
            }
    except Exception:
        last_run_payload = None

    cli_runtime: str | None = None
    cli_runtime_error: str | None = None
    try:
        current_runtime = resolve_syke_runtime()
        cli_runtime = describe_runtime_target(current_runtime)
    except Exception as exc:
        cli_runtime_error = str(exc)

    launcher_target: str | None = None
    launcher_error: str | None = None
    try:
        runtime = resolve_background_syke_runtime()
        launcher_target = describe_runtime_target(runtime)
    except Exception as exc:
        launcher_error = str(exc)

    if use_json:
        click.echo(
            json.dumps(
                {
                    "ok": True,
                    "user": user_id,
                    "running": running,
                    "pid": pid,
                    "state": daemon_info.get("state"),
                    "process_source": daemon_info.get("process_source"),
                    "service": service,
                    "log_path": str(LOG_PATH),
                    "cli_runtime": cli_runtime,
                    "cli_runtime_error": cli_runtime_error,
                    "launcher": str(SYKE_BIN),
                    "launcher_target": launcher_target,
                    "launcher_error": launcher_error,
                    "warm_runtime": warm_runtime,
                    "persistence": persistence,
                    "version": __version__,
                    "last_run": last_run_payload,
                    "selected_sources": (
                        list(selected_sources) if selected_sources is not None else None
                    ),
                    "selection_mode": selection_mode,
                },
                indent=2,
            )
        )
        return

    console.print("[bold]syke daemon status[/bold]")
    running_text = f"[green]✓[/green] PID {pid}" if running else "[red]✗[/red] not running"
    console.print(f"  Running:  {running_text}")
    if service.get("registered") and not running:
        if service.get("stale"):
            console.print(
                "  Service:  [yellow]stale[/yellow]"
                f" ({'; '.join(cast(list[str], service.get('stale_reasons') or []))})"
            )
        else:
            exit_status = service.get("last_exit_status")
            if exit_status is None:
                exit_status = "?"
            console.print(
                f"  Service:  {service.get('manager')} registered (last exit: {exit_status})"
            )
    if last_run_payload:
        ts = _compact_timestamp(last_run_payload.get("completed_at"))
        ok = "[green]✓[/green]" if last_run_payload.get("success") else "[red]✗[/red]"
        console.print(f"  Last run: {ts}  {ok}")
    else:
        console.print("  Last run: [dim]no data yet[/dim]")
    console.print(f"  Log:      {LOG_PATH}  [dim](syke daemon logs to view)[/dim]")
    if selected_sources is None:
        console.print("  Sources:  [dim]all detected sources[/dim]")
    elif selected_sources:
        console.print(f"  Sources:  {', '.join(selected_sources)}")
    else:
        console.print("  Sources:  [yellow]none selected[/yellow]")
    if warm_runtime.get("alive"):
        binding = (
            f"{warm_runtime.get('provider') or '(unknown)'} / "
            f"{warm_runtime.get('model') or '(unknown)'}"
        )
        runtime_pid = warm_runtime.get("runtime_pid")
        detail = f"runtime pid {runtime_pid}" if runtime_pid is not None else None
        if detail:
            console.print(f"  Warm:     {binding}  [dim]({detail})[/dim]")
        else:
            console.print(f"  Warm:     {binding}")
    elif running:
        console.print(
            f"  Warm:     [yellow]unavailable[/yellow] ({warm_runtime.get('detail') or 'unknown'})"
        )
    if cli_runtime is not None:
        console.print(f"  CLI:      {cli_runtime}")
    else:
        console.print(f"  CLI:      [yellow]unavailable: {cli_runtime_error}[/yellow]")
    if launcher_target is not None:
        console.print(f"  Launcher: {SYKE_BIN}")
        console.print(f"  Target:   {launcher_target}")
    else:
        console.print(f"  Launcher: {SYKE_BIN}  [yellow]unavailable: {launcher_error}[/yellow]")
    if persistence:
        console.print(
            "  Persistence: "
            f"{persistence.get('manager')}  [dim]({persistence.get('restart_policy')})[/dim]"
        )
        if persistence.get("requires_linger_for_boot"):
            console.print("    [dim]boot persistence requires loginctl linger[/dim]")

    from syke.version_check import cached_update_available

    update_avail, latest_cached = cached_update_available(__version__)
    console.print(f"  Version:  [cyan]{__version__}[/cyan]", end="")
    if update_avail and latest_cached:
        console.print(
            f"  [yellow]Update available: {latest_cached} — run: syke setup update[/yellow]"
        )
    else:
        console.print()


@daemon.command("run", hidden=True)
@click.option(
    "--interval",
    type=int,
    default=DAEMON_INTERVAL,
    show_default=True,
    help="Cycle interval in seconds (config daemon.interval)",
)
@click.pass_context
def daemon_run(ctx: click.Context, interval: int) -> None:
    from syke.daemon.daemon import SykeDaemon

    daemon_instance = SykeDaemon(ctx.obj["user"], interval=interval)
    daemon_instance.run()


@daemon.command()
@click.option("-n", "--lines", default=50, help="Number of lines to show (default: 50)")
@click.option("-f", "--follow", is_flag=True, help="Follow log output (like tail -f)")
@click.option("--errors", is_flag=True, help="Show only ERROR lines")
@click.option("--json", "use_json", is_flag=True, help="Output as JSON")
@click.pass_context
def logs(ctx: click.Context, lines: int, follow: bool, errors: bool, use_json: bool) -> None:
    import time

    from syke.daemon.daemon import LOG_PATH

    if use_json and follow:
        raise click.UsageError("--json and --follow are mutually exclusive.")

    if not LOG_PATH.exists():
        if use_json:
            click.echo(
                json.dumps(
                    {
                        "ok": False,
                        "path": str(LOG_PATH),
                        "detail": f"No daemon log found at {LOG_PATH}",
                        "lines": [],
                    },
                    indent=2,
                )
            )
        else:
            console.print(f"[yellow]No daemon log found at {LOG_PATH}[/yellow]")
            console.print("[dim]Is the background service installed? Run: syke daemon start[/dim]")
        return

    if follow:
        with open(LOG_PATH) as f:
            f.seek(0, 2)
            while True:
                line = f.readline()
                if line:
                    if not errors or " ERROR " in line:
                        console.print(line.rstrip())
                else:
                    time.sleep(0.2)
    else:
        all_lines = LOG_PATH.read_text().splitlines()
        tail = list(deque(all_lines, maxlen=lines))
        if errors:
            tail = [line for line in tail if " ERROR " in line]
        if use_json:
            click.echo(
                json.dumps(
                    {
                        "ok": True,
                        "path": str(LOG_PATH),
                        "requested_lines": lines,
                        "errors_only": errors,
                        "lines": tail,
                    },
                    indent=2,
                )
            )
        else:
            for line in tail:
                console.print(line)


@click.command("self-update")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation prompt")
@click.pass_context
def self_update(ctx: click.Context, yes: bool) -> None:
    from syke.daemon.daemon import daemon_process_state, install_and_start, stop_and_unload
    from syke.version_check import check_update_available

    user_id = ctx.obj["user"]
    installed = __version__
    update_available, latest = check_update_available(installed)

    console.print(f"  Installed: [cyan]{installed}[/cyan]")
    if latest:
        console.print(f"  Latest:    [cyan]{latest}[/cyan]")
    else:
        raise click.ClickException("Could not reach PyPI — check your connection.")
    if not update_available:
        console.print("[green]Already up to date.[/green]")
        return

    method = detect_install_method()

    if method == "uvx":
        console.print(
            "\n[yellow]Installed via uvx — uvx fetches the latest version automatically.[/yellow]"
        )
        console.print("  No action needed: uvx syke ... always uses the latest PyPI release.")
        return
    if method == "source":
        console.print("\n[yellow]Source install detected — update manually:[/yellow]")
        console.print("  git pull && syke install-current")
        return

    if not yes:
        click.confirm(f"\nUpgrade syke {installed} → {latest}?", abort=True)

    process = daemon_process_state()
    was_running = bool(process.get("running"))
    if was_running:
        console.print("  Stopping daemon...")
        stop_and_unload()
        stop_snapshot = daemon_state.wait_for_daemon_shutdown(user_id)
        if stop_snapshot.get("running") or stop_snapshot.get("registered"):
            raise click.ClickException("Daemon did not stop cleanly. Update aborted.")

    def _restore_after_failure() -> str:
        if not was_running:
            return ""
        try:
            install_and_start(user_id)
            readiness = daemon_state.wait_for_daemon_startup(user_id)
        except Exception as exc:
            return f" Previous daemon could not be restored: {exc}"
        ipc = cast(dict[str, object], readiness.get("ipc") or {})
        if readiness.get("running") and ipc.get("ok"):
            return " Previous daemon restored."
        return " Previous daemon remains unavailable; run `syke daemon start`."

    if method == "pipx":
        cmd = ["pipx", "upgrade", "syke"]
    elif method == "uv_tool":
        cmd = ["uv", "tool", "upgrade", "syke"]
    else:
        cmd = [sys.executable, "-m", "pip", "install", "--upgrade", "syke"]

    console.print(f"  Running: {' '.join(cmd)}")
    try:
        result = subprocess.run(cmd, timeout=300, check=False)
    except subprocess.TimeoutExpired as exc:
        raise click.ClickException(f"Upgrade timed out.{_restore_after_failure()}") from exc
    if result.returncode != 0:
        raise click.ClickException(f"Upgrade failed.{_restore_after_failure()}")

    if was_running:
        console.print("  Restarting daemon...")
        try:
            install_and_start(user_id)
            readiness = daemon_state.wait_for_daemon_startup(user_id)
        except Exception as exc:
            raise click.ClickException(
                f"syke upgraded to {latest}, but daemon restart failed: {exc}"
            ) from exc
        ipc = cast(dict[str, object], readiness["ipc"])
        if readiness.get("running") and ipc.get("ok"):
            console.print(f"[green]✓[/green] syke upgraded to {latest}.")
            return
        if readiness.get("running"):
            raise click.ClickException(
                f"syke upgraded to {latest}, but warm ask is not ready: {ipc.get('detail')}"
            )
        if readiness.get("registered"):
            raise click.ClickException(
                f"syke upgraded to {latest}, but the daemon service is only registered; "
                "no live background process is confirmed."
            )
        raise click.ClickException(
            f"syke upgraded to {latest}, but daemon restart is not confirmed."
        )

    console.print(f"[green]✓[/green] syke upgraded to {latest}.")
