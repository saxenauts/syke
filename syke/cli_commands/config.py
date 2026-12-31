"""Config command family for the Syke CLI."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import cast

import click

from syke.cli_support.providers import provider_payload
from syke.cli_support.render import console, render_kv_section


@click.group(invoke_without_command=True)
@click.option("--json", "use_json", is_flag=True, help="Output effective config as JSON")
@click.pass_context
def config(ctx: click.Context, use_json: bool) -> None:
    """Manage local and network Syke configuration (~/.syke/config.toml & network/config.json)."""
    if ctx.invoked_subcommand is None:
        ctx.invoke(config_show, use_json=use_json)


@config.command("init")
@click.option("--force", is_flag=True, help="Overwrite existing config file")
@click.pass_context
def config_init(ctx: click.Context, force: bool) -> None:
    """Generate default config.toml with comments."""
    from syke.config_file import CONFIG_PATH, generate_default_config

    if CONFIG_PATH.exists() and not force:
        console.print(f"[yellow]Config already exists:[/yellow] {CONFIG_PATH}")
        console.print("[dim]Use --force to overwrite.[/dim]")
        return

    user_id = ctx.obj["user"]
    content = generate_default_config(user=user_id)
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(content)
    console.print(f"[green]✓[/green] Wrote {CONFIG_PATH}")


@config.command("show")
@click.option("--raw", is_flag=True, help="Show raw TOML file contents")
@click.option(
    "--json", "use_json", is_flag=True, help="Output unified local + network config as JSON"
)
@click.pass_context
def config_show(ctx: click.Context, raw: bool, use_json: bool) -> None:
    """Show effective local + network configuration — what's actually running."""
    from syke import config as c
    from syke import config_file
    from syke.config_file import CONFIG_PATH
    from syke.net.keys import load_network_config
    from syke.time import resolve_user_tz

    if raw:
        if CONFIG_PATH.exists():
            console.print(CONFIG_PATH.read_text())
        else:
            console.print(f"[dim]No config file at {CONFIG_PATH}[/dim]")
        return

    provider_id, provider_source, provider_details = _resolve_provider_display()
    net_cfg = load_network_config()
    owner_pubkey = _read_owner_pubkey_readonly()
    tz = resolve_user_tz()
    tz_display = str(tz) if str(tz) != c.SYKE_TIMEZONE else c.SYKE_TIMEZONE
    if c.SYKE_TIMEZONE == "auto":
        tz_display = f"{tz} (auto)"

    if use_json:
        click.echo(
            json.dumps(
                {
                    "ok": True,
                    "config_path": str(CONFIG_PATH),
                    "config_loaded": CONFIG_PATH.exists() and not config_file.LOAD_ERROR,
                    "load_error": config_file.LOAD_ERROR,
                    "provider": {
                        "active": provider_id,
                        "source": provider_source,
                        **provider_details,
                    },
                    "synthesis": {
                        "thinking_level": c.SYNC_THINKING_LEVEL,
                        "timeout_s": c.SYNC_TIMEOUT,
                        "first_run_timeout_s": c.FIRST_RUN_SYNC_TIMEOUT,
                    },
                    "ask": {
                        "thinking_level": c.ASK_THINKING_LEVEL,
                        "timeout_s": c.ASK_TIMEOUT,
                        "interactive_timeout_s": c.INTERACTIVE_ASK_TIMEOUT,
                    },
                    "daemon": {"interval_s": c.DAEMON_INTERVAL},
                    "budget": {
                        "monthly_usd": c.MONTHLY_BUDGET_USD,
                        "period_start": c.BUDGET_PERIOD_START,
                    },
                    "identity": {
                        "user": c.DEFAULT_USER,
                        "timezone": tz_display,
                        "home": str(c.SYKE_HOME),
                    },
                    "network": {
                        "owner_pubkey": owner_pubkey,
                        "relay_url": net_cfg.relay_url,
                        "viewer_url": net_cfg.viewer_url,
                        "public_url": net_cfg.public_url,
                        "backup_relays": list(net_cfg.backup_relays),
                        "config_path": str(c.SYKE_HOME / "network" / "config.json"),
                    },
                },
                indent=2,
            )
        )
        return

    console.print("[bold]syke setup config[/bold]")

    if config_file.LOAD_ERROR:
        state = f" [red](invalid, using defaults: {config_file.LOAD_ERROR})[/red]"
    elif CONFIG_PATH.exists():
        state = " [green](loaded)[/green]"
    else:
        state = " [dim](defaults)[/dim]"
    console.print(f"  [dim]File:[/dim] {CONFIG_PATH}{state}")
    console.print()

    console.print("  [bold]Provider[/bold]")
    if provider_id:
        console.print(f"    active: [cyan]{provider_id}[/cyan] [dim]({provider_source})[/dim]")
        for key, val in provider_details.items():
            console.print(f"    {key}: [cyan]{val}[/cyan]")
    else:
        console.print(
            "    active: [yellow](none)[/yellow]"
            " — run syke setup or syke setup auth set <provider> ... --use"
        )
    console.print()

    render_kv_section(
        "Synthesis",
        {
            "thinking level": c.SYNC_THINKING_LEVEL,
            "timeout": f"{c.SYNC_TIMEOUT}s",
            "first run timeout": f"{c.FIRST_RUN_SYNC_TIMEOUT}s",
        },
    )
    render_kv_section(
        "Ask",
        {
            "thinking level": c.ASK_THINKING_LEVEL,
            "timeout": f"{c.ASK_TIMEOUT}s",
            "interactive timeout": f"{c.INTERACTIVE_ASK_TIMEOUT}s",
        },
    )
    render_kv_section(
        "Daemon",
        {"interval": f"{c.DAEMON_INTERVAL}s ({c.DAEMON_INTERVAL // 60} min)"},
    )
    budget_fields = {
        "monthly cap": (
            f"${c.MONTHLY_BUDGET_USD:.2f}/mo (all providers)"
            if c.MONTHLY_BUDGET_USD > 0
            else "unlimited"
        )
    }
    if c.BUDGET_PERIOD_START:
        budget_fields["period start"] = c.BUDGET_PERIOD_START
    render_kv_section("Budget", budget_fields)
    render_kv_section(
        "Network",
        {
            "owner pubkey": owner_pubkey or "(not initialized yet — run syke setup relay id)",
            "relay": net_cfg.relay_url,
            "viewer": net_cfg.viewer_url,
            "public": net_cfg.public_url,
            "backup relays": ", ".join(net_cfg.backup_relays) or "(none)",
        },
    )
    render_kv_section(
        "Identity",
        {
            "user": c.DEFAULT_USER,
            "timezone": tz_display,
            "home": str(c.SYKE_HOME),
        },
    )


@config.command("set")
@click.argument("key")
@click.argument("value")
@click.option("--json", "use_json", is_flag=True, help="Output updated setting as JSON")
def config_set(key: str, value: str, use_json: bool) -> None:
    """Update an internal Syke config.toml setting (e.g. ask.interactive_timeout 300)."""
    from syke.llm.runtime_control import CONFIG_UPDATE_SPECS, update_config_value

    try:
        path, parsed_val = update_config_value(key, value)
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc
    if use_json:
        click.echo(
            json.dumps(
                {
                    "ok": True,
                    "key": key.strip(),
                    "value": parsed_val,
                    "config_path": str(path),
                    "editable_keys": sorted(CONFIG_UPDATE_SPECS),
                },
                indent=2,
            )
        )
        return
    console.print(f"[green]✓[/green] Set [bold]{key.strip()}[/bold] = {parsed_val} in {path}")


@config.command("set-network")
@click.option("--relay", default=None, help="Set primary relay URL (e.g. https://relay.mysyke.com)")
@click.option("--viewer", default=None, help="Set static viewer URL (e.g. https://view.mysyke.com)")
@click.option("--public-url", default=None, help="Set public pages base URL")
@click.option("--add-backup-relay", default=None, help="Append a backup relay URL")
@click.option("--clear-backup-relays", is_flag=True, help="Clear all backup relay URLs")
@click.option("--json", "use_json", is_flag=True, help="Output updated network config as JSON")
def config_set_network(
    relay: str | None,
    viewer: str | None,
    public_url: str | None,
    add_backup_relay: str | None,
    clear_backup_relays: bool,
    use_json: bool,
) -> None:
    """Update relay, viewer, or public snapshot endpoints in ~/.syke/network/config.json."""
    from syke.net.keys import (
        NetworkConfig,
        load_network_config,
        public_url_after_relay_switch,
        save_network_config,
    )

    cur = load_network_config()

    relay_norm = normalize_relay_url(relay, "--relay")
    backup_norm = normalize_relay_url(add_backup_relay, "--add-backup-relay")
    require_http_url(viewer, "--viewer")
    require_http_url(public_url, "--public-url")

    backups = () if clear_backup_relays else cur.backup_relays
    if backup_norm:
        if backup_norm not in backups:
            backups = (*backups, backup_norm)

    if public_url:
        new_public = public_url.strip().rstrip("/")
    elif relay_norm:
        new_public = public_url_after_relay_switch(
            old_relay=cur.relay_url, new_relay=relay_norm, current_public=cur.public_url
        )
    else:
        new_public = cur.public_url

    updated = NetworkConfig(
        relay_url=(relay_norm if relay_norm else cur.relay_url),
        viewer_url=(viewer.strip().rstrip("/") if viewer else cur.viewer_url),
        public_url=new_public,
        backup_relays=backups,
        lan_peers=cur.lan_peers,
    )
    path = save_network_config(updated)
    out = {
        "ok": True,
        "config_path": str(path),
        "relay_url": updated.relay_url,
        "viewer_url": updated.viewer_url,
        "public_url": updated.public_url,
        "backup_relays": list(updated.backup_relays),
    }
    if use_json:
        click.echo(json.dumps(out, indent=2))
        return
    console.print(f"[green]✓[/green] Updated {path}")
    console.print(f"  Relay:  {updated.relay_url}")
    console.print(f"  Viewer: {updated.viewer_url}")
    console.print(f"  Public: {updated.public_url}")
    if updated.backup_relays:
        console.print(f"  Backup: {', '.join(updated.backup_relays)}")


@config.command("path")
def config_path() -> None:
    """Print config file path."""
    from syke.config_file import CONFIG_PATH

    click.echo(CONFIG_PATH)


@config.command("pi-state-audit", hidden=True)
@click.option("-n", "--lines", default=50, help="Number of lines to show")
@click.option("-f", "--follow", is_flag=True, help="Follow the audit log")
def config_pi_state_audit(lines: int, follow: bool) -> None:
    """Show Syke-side Pi state audit events."""
    from collections import deque

    from syke.pi_state import get_pi_state_audit_path

    path = get_pi_state_audit_path()
    if not path.exists():
        console.print(f"[yellow]No Pi state audit log found at {path}[/yellow]")
        return

    if follow:
        with path.open(encoding="utf-8") as handle:
            handle.seek(0, 2)
            try:
                while True:
                    line = handle.readline()
                    if line:
                        console.print(line.rstrip())
                    else:
                        time.sleep(0.5)
            except KeyboardInterrupt:
                console.print("\n[dim]Stopped.[/dim]")
        return

    with path.open(encoding="utf-8") as handle:
        for line in deque(handle, maxlen=lines):
            console.print(line.rstrip())


@config.command("watch-pi-state", hidden=True)
@click.option("--interval", default=0.5, show_default=True, help="Polling interval in seconds")
def config_watch_pi_state(interval: float) -> None:
    """Watch Pi settings and Syke audit changes during a repro."""
    from syke.pi_state import get_pi_settings_path, get_pi_state_audit_path

    settings_path = get_pi_settings_path()
    audit_path = get_pi_state_audit_path()

    def _fingerprint(path) -> tuple[float | None, str | None]:
        if not path.exists():
            return None, None
        raw = path.read_bytes()
        return path.stat().st_mtime, hashlib.sha256(raw).hexdigest()[:12]

    def _read_text(path) -> str:
        if not path.exists():
            return "(missing)"
        return path.read_text(encoding="utf-8").strip()

    settings_fp = _fingerprint(settings_path)
    audit_fp = _fingerprint(audit_path)
    audit_lines_seen = 0
    if audit_path.exists():
        audit_lines_seen = sum(1 for _ in audit_path.open(encoding="utf-8"))

    console.print(f"[bold]Watching[/bold] {settings_path}")
    console.print(f"[dim]Audit log:[/dim] {audit_path}")
    console.print(f"[dim]Current settings:[/dim] {_read_text(settings_path)}")

    try:
        while True:
            new_settings_fp = _fingerprint(settings_path)
            new_audit_fp = _fingerprint(audit_path)

            if new_audit_fp != audit_fp and audit_path.exists():
                with audit_path.open(encoding="utf-8") as handle:
                    lines = handle.readlines()
                new_lines = lines[audit_lines_seen:]
                for line in new_lines:
                    console.print(f"[cyan]AUDIT[/cyan] {line.rstrip()}")
                audit_lines_seen = len(lines)
                audit_fp = new_audit_fp

            if new_settings_fp != settings_fp:
                payload = {
                    "path": str(settings_path),
                    "fingerprint": new_settings_fp[1],
                    "content": _read_text(settings_path),
                }
                console.print(f"[yellow]SETTINGS CHANGED[/yellow] {json.dumps(payload)}")
                settings_fp = new_settings_fp

            time.sleep(max(interval, 0.1))
    except KeyboardInterrupt:
        console.print("\n[dim]Stopped.[/dim]")


def normalize_relay_url(raw_val: str | None, label: str) -> str | None:
    """Return an http(s) relay base URL; wss:// and ws:// map to https:// and http://."""
    if raw_val is None:
        return None
    cleaned = raw_val.strip().rstrip("/")
    if cleaned.startswith("wss://"):
        return "https://" + cleaned[len("wss://") :]
    if cleaned.startswith("ws://"):
        return "http://" + cleaned[len("ws://") :]
    if not cleaned.startswith(("https://", "http://")):
        raise click.BadParameter(f"{label} must start with https://, http://, wss://, or ws://")
    return cleaned


def require_http_url(raw_val: str | None, label: str) -> None:
    if raw_val is not None and not raw_val.strip().startswith(("https://", "http://")):
        raise click.BadParameter(f"{label} must start with https:// or http://")


def _read_owner_pubkey_readonly(*, home: Path | None = None) -> str | None:
    """Read the 64-hex owner pubkey if initialized, without creating dirs or minting keys."""
    try:
        base = (home or Path.home()).expanduser().resolve()
        net_dir = base / ".syke" / "network"
        devices_path = net_dir / "devices.json"
        if devices_path.is_file():
            raw = json.loads(devices_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                pk = str(raw.get("owner_pubkey") or "").strip().lower()
                if len(pk) == 64 and all(ch in "0123456789abcdef" for ch in pk):
                    return pk
        owner_key_path = net_dir / "keys" / "owner.nsec"
        if owner_key_path.is_file():
            from nostr_sdk import Keys

            raw_secret = owner_key_path.read_text(encoding="utf-8").strip()
            if raw_secret:
                return Keys.parse(raw_secret).public_key().to_hex()
    except Exception:
        return None
    return None


def _resolve_provider_display() -> tuple[str | None, str, dict[str, str]]:
    info = provider_payload(None)
    if not info.get("configured"):
        return None, "", {}

    details = {
        "auth": str(info.get("auth_source") or "missing"),
        "runtime model": str(info.get("model") or "(none)"),
        "endpoint": str(info.get("endpoint") or "(none)"),
        "routing": str(info.get("runtime_provider") or "unknown"),
    }
    return cast(str | None, info.get("id")), str(info.get("source") or "Pi settings"), details
