"""Transparent plain-English due-diligence and network-boundary audit (`syke trust`)."""

from __future__ import annotations

import json
import time
from pathlib import Path

import click
from rich.console import Console

from syke.config import user_syke_db_path
from syke.net.devices import active_peer_pubkeys, has_coadmin_authority, load_devices_state
from syke.net.keys import load_network_config
from syke.net.outbox import NetOutboxDB
from syke.net.peer_state import PeerStateDB
from syke.pages.store import load_pins, network_dir

console = Console()


def _detect_llm_provider() -> str:
    try:
        from syke.llm.env import resolve_provider

        return resolve_provider().id
    except Exception:
        return "not configured"


def _read_share_audit_entries() -> list[dict[str, object]]:
    path = network_dir() / "shares.jsonl"
    if not path.is_file():
        return []
    out: list[dict[str, object]] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(raw, dict):
                out.append(
                    {
                        k: v
                        for k, v in raw.items()
                        if k not in {"key", "key_b64", "key_b64url", "secret", "owner_secret_hex"}
                    }
                )
    except OSError:
        return []
    out.sort(key=lambda x: int(x.get("created_at") or 0), reverse=True)
    return out


def build_trust_report(user_id: str) -> dict[str, object]:
    db_path = Path(user_syke_db_path(user_id))
    net_cfg = load_network_config()
    devices = load_devices_state()
    peers = devices.get("peers", {}) if isinstance(devices.get("peers"), dict) else {}
    active_peers = active_peer_pubkeys(devices)
    revoked = devices.get("revoked", {}) if isinstance(devices.get("revoked"), dict) else {}
    pins = load_pins()
    now = int(time.time())
    active_pins = [
        p for p in pins if not p.get("expires_at") or int(p.get("expires_at") or 0) > now
    ]
    local_ids = {str(p.get("id") or str(p.get("sha256") or "")[:12]) for p in active_pins}
    local_shas = {str(p.get("sha256") or "").lower() for p in active_pins if p.get("sha256")}
    outbox_db = NetOutboxDB()
    synced_cards = outbox_db.list_cards(include_keys=False)
    synced_only = [
        c
        for c in synced_cards
        if str(c.get("card_id") or "") not in local_ids
        and str(c.get("sha256") or "").lower() not in local_shas
    ]
    local_pages_count = len(active_pins)
    synced_pages_count = len(synced_only)
    total_pages_count = local_pages_count + synced_pages_count
    share_entries = _read_share_audit_entries()
    outbox_stats = outbox_db.snapshot_counts()
    peer_notes = PeerStateDB().list_peer_notes(limit=100)
    sync_active = bool(devices.get("owner_pubkey") and active_peers)
    if sync_active:
        relay_mode = "active"
    elif pins or share_entries:
        relay_mode = "pages_only"
    else:
        relay_mode = "dormant"

    recent_shares = [
        {
            "mode": str(s.get("mode") or "share"),
            "title": str(s.get("title") or "Untitled"),
            "slug": str(s.get("slug") or ""),
            "sha256_prefix": str(s.get("sha256") or "")[:12],
            "created_at": int(s.get("created_at") or 0),
        }
        for s in share_entries[:5]
    ]

    return {
        "local_brain": str(db_path),
        "llm_provider_egress": _detect_llm_provider(),
        "network_sync_active": sync_active,
        "relay_mode": relay_mode,
        "coadmin_authority": has_coadmin_authority(devices),
        "relay_url": net_cfg.relay_url,
        "backup_relays": list(net_cfg.backup_relays),
        "viewer_url": net_cfg.viewer_url,
        "public_url": net_cfg.public_url,
        "paired_devices": [
            {
                "name": str(info.get("name") or pk[:12]),
                "os": str(info.get("os") or "unknown"),
                "is_admin": bool(info.get("is_admin", False)),
                "pubkey_prefix": pk[:12],
            }
            for pk, info in peers.items()
            if isinstance(info, dict)
        ],
        "revoked_devices_count": len(revoked),
        "peer_notes_cached": len(peer_notes),
        "pinned_pages_count": len(pins),
        "local_pages_count": local_pages_count,
        "synced_pages_count": synced_pages_count,
        "total_pages_count": total_pages_count,
        "share_audit_count": len(share_entries),
        "recent_shares": recent_shares,
        "outbox": outbox_stats,
        "sleeping_device_transmits_bytes": 0,
    }


@click.group(
    invoke_without_command=True,
    short_help="Security boundary audit, health doctor (--fix), status, cost, search, and panic.",
)
@click.option("--json", "use_json", is_flag=True, help="Output as JSON")
@click.pass_context
def trust(ctx: click.Context, use_json: bool) -> None:
    """Inspect exactly what stays local, what leaves this computer, and system health."""
    if ctx.invoked_subcommand is not None:
        return

    user_id = ctx.obj["user"]
    report = build_trust_report(user_id)
    if use_json:
        click.echo(json.dumps(report, indent=2))
        return

    console.print("\n[bold]SYKE TRUST & NETWORK BOUNDARY[/bold]")
    console.print("─" * 62)
    console.print(
        f"  Local brain:        {report['local_brain']} "
        "[green](stays on this disk — never merged)[/green]"
    )
    console.print(
        f"  LLM provider:       {report['llm_provider_egress']} "
        "[dim](used only when Syke thinks/asks)[/dim]"
    )
    if report["relay_mode"] == "active":
        console.print(
            f"  Network relay:      {report['relay_url']} "
            "[green](blind E2EE · swap anytime via `syke setup config set-network --relay`)[/green]"
        )
    elif report["relay_mode"] == "pages_only":
        console.print(
            f"  Network relay:      {report['relay_url']} "
            "[yellow](pages/links only · no paired sync socket running)[/yellow]"
        )
    else:
        console.print(
            "  Network relay:      [green]OFF (dormant, 0 bytes)[/green] "
            "[dim](no network sockets until you pair or save a page)[/dim]"
        )

    paired = report["paired_devices"]
    if isinstance(paired, list) and paired:
        console.print(
            f"  Paired devices:     {len(paired)} "
            "[dim](revoke anytime via `syke peers revoke <name>`)[/dim]"
        )
        for d in paired:
            adm = r" \[co-admin]" if d.get("is_admin") else ""
            console.print(f"    • {d['name']} ({d['os']}){adm} \\[{d['pubkey_prefix']}…]")
    else:
        console.print("  Paired devices:     0 (this machine only)")

    console.print(
        f"  Partitioned notes:  {report['peer_notes_cached']} cached in "
        "~/.syke/network/peer_state.sqlite"
    )
    console.print(
        f"  Saved pages:        {report['total_pages_count']} "
        f"({report['local_pages_count']} local, {report['synced_pages_count']} synced) · "
        f"Share audit entries: {report['share_audit_count']}"
    )
    recent_shares = report.get("recent_shares")
    if isinstance(recent_shares, list) and recent_shares:
        for s in recent_shares:
            if not isinstance(s, dict):
                continue
            ident = s.get("slug") or s.get("sha256_prefix") or "link"
            console.print(f"    • \\[{s.get('mode')}] {s.get('title')} [dim]({ident})[/dim]")
    console.print(
        "  Sleeping machine:   [green]0 bytes transmitted while asleep[/green] "
        "(dead-drop mailbox wakes only when your machine wakes)"
    )
    console.print(
        "  Viewer split-trust: Open-source static viewer at "
        f"{report['viewer_url']} (or run locally: `syke page open`)"
    )
    console.print(
        "\n[dim]More diagnostics: `syke trust doctor --fix` · "
        "`syke trust status` · `syke trust cost`[/dim]"
    )
    console.print(
        '[dim]Due-diligence tip: "Inspect ~/.syke/network/ and syke/net/ — '
        'verify nothing uploads unprompted."[/dim]\n'
    )


@trust.command("search")
@click.argument("query", nargs=-1, required=True)
@click.option("--json", "use_json", is_flag=True, help="Output structured JSON")
def trust_search(query: tuple[str, ...], use_json: bool) -> None:
    """Offline capability finder: search Syke commands and workflows by intent."""
    from syke.cli_support.discovery import search_capabilities

    raw_query = " ".join(query).strip()
    result = search_capabilities(raw_query)
    if use_json:
        click.echo(json.dumps(result, indent=2))
        return
    matches = result.get("matches", [])
    if not matches:
        console.print(
            f"[dim]No commands matched {raw_query!r}. Try `syke --json` or `syke --help`.[/dim]"
        )
        return
    console.print(f"[bold]Syke capabilities matching {raw_query!r}[/bold]\n")
    for item in matches:
        safety = f" [yellow]({item['safety']})[/yellow]" if item["safety"] != "auto_allowed" else ""
        display_cmd = item.get("example") or item["command"]
        console.print(f"  [cyan]{display_cmd}[/cyan]{safety}")
        console.print(f"    {item['summary']}")
        if item.get("note"):
            console.print(f"    [dim]{item['note']}[/dim]")


@trust.command("panic")
@click.option("--json", "use_json", is_flag=True, help="Output structured JSON")
@click.pass_context
def trust_panic(ctx: click.Context, use_json: bool) -> None:
    """[HUMAN-ONLY] Emergency stop of the local Syke daemon + device revocation steps."""
    from syke.cli_commands.share import _is_agent_environment
    from syke.cli_support.exit_codes import EXIT_HUMAN_REQUIRED, build_error_envelope

    if _is_agent_environment():
        err = build_error_envelope(
            command="syke trust panic",
            code="HUMAN_APPROVAL_REQUIRED",
            message=(
                "Blocked: `syke trust panic` is a human-only emergency shutdown command "
                "and cannot run inside an AI agent harness."
            ),
            recovery_hint="Ask the human to run `syke trust panic` directly in their own terminal.",
            human_command="syke trust panic",
        )
        if use_json:
            click.echo(json.dumps(err, indent=2))
        else:
            console.print(f"[red]Blocked:[/red] {err['error']['message']}")
        ctx.exit(EXIT_HUMAN_REQUIRED)
        return

    devices = load_devices_state()
    peers = devices.get("peers", {}) if isinstance(devices.get("peers"), dict) else {}
    revoked = devices.get("revoked", {}) if isinstance(devices.get("revoked"), dict) else {}
    active_names = [
        str(info.get("name") or pk[:12])
        for pk, info in peers.items()
        if pk not in revoked and isinstance(info, dict)
    ]

    console.print("[bold red]SYKE EMERGENCY PANIC[/bold red]")
    console.print(
        "  This stops your local Syke background daemon and shows exact revocation commands."
    )
    if active_names:
        console.print(f"  Active paired devices: {', '.join(active_names)}")
    if not click.confirm("Proceed with stopping the local Syke daemon?", default=False):
        console.print("[dim]Cancelled.[/dim]")
        return

    from syke.daemon.daemon import stop_and_unload

    stop_and_unload()
    revoke_cmds = [f"syke peers revoke {name}" for name in active_names]
    if use_json:
        click.echo(
            json.dumps(
                {
                    "ok": True,
                    "daemon_stopped": True,
                    "revoke_commands": revoke_cmds,
                    "keys_dir": str(network_dir() / "keys"),
                },
                indent=2,
            )
        )
        return
    console.print("[green]✓[/green] Local Syke daemon stopped.")
    if revoke_cmds:
        console.print("\nTo revoke compromised devices from your mesh:")
        for cmd in revoke_cmds:
            console.print(f"  [bold]{cmd}[/bold]")
    console.print(
        f"\n[dim]To wipe local device keys completely: rm -rf {network_dir() / 'keys'}[/dim]"
    )


def _attach_trust_subcommands() -> None:
    from syke.cli_commands.maintenance import cost
    from syke.cli_commands.status import doctor, status

    trust.add_command(doctor, name="doctor")
    trust.add_command(status, name="status")
    trust.add_command(cost, name="cost")


_attach_trust_subcommands()
