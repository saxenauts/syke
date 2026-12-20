"""Local Syke web UI command — prints (and optionally opens) the loopback URL."""

from __future__ import annotations

import webbrowser
from urllib.parse import quote

import click

from syke.cli_commands.page import _is_agent_env
from syke.cli_support.render import console
from syke.config import WEB_ENABLED, WEB_PORT
from syke.daemon.web import read_web_session_token, web_server_status


@click.command("web")
@click.option("--open", "open_browser", is_flag=True, help="Open the URL in your default browser.")
def web(open_browser: bool) -> None:
    """Print or open the local Syke web UI (`syke setup web`)."""
    if not WEB_ENABLED:
        console.print("[yellow]Web UI disabled[/yellow] (SYKE_WEB_ENABLED=0). Re-enable to use.")
        return
    status = web_server_status(WEB_PORT)
    url = status["url"]
    console.print(f"[bold]Syke web:[/bold] {url}")
    if status["reachable"]:
        console.print("  [green]daemon serving[/green]  · localhost only")
    else:
        console.print(
            "  [yellow]not reachable[/yellow]  · is the daemon running? "
            "Try [cyan]syke setup daemon start[/cyan]"
        )
    if open_browser and status["reachable"]:
        token = read_web_session_token()
        open_url = f"{url.rstrip('/')}/#auth={quote(token, safe='')}" if token else url
        if token and not _is_agent_env():
            console.print("  [dim]Opening authenticated local session in browser…[/dim]")
        webbrowser.open(open_url)
