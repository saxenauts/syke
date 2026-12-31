"""Unified `peers` command group — symmetric machine & phone/browser pairing, ping, notes, sync."""

from __future__ import annotations

import json
import sys
import time
from typing import Any, NoReturn
from urllib.parse import quote

import click
from rich.console import Console

from syke.cli_support.exit_codes import EXIT_HUMAN_REQUIRED, EXIT_RUNTIME, build_error_envelope
from syke.config import DEFAULT_USER
from syke.daemon.ipc import (
    DaemonIpcProtocolError,
    DaemonIpcUnavailable,
    daemon_peer_list,
    poke_daemon_net,
)
from syke.net import ask_remote
from syke.net.ask_remote import (
    RemotePeerError,
    ping_peers_live,
    resolve_peer_target,
)
from syke.net.devices import (
    active_peer_pubkeys,
    build_allowlist_update_event,
    build_roster_event,
    has_coadmin_authority,
    load_devices_state,
    revoke_device,
    save_devices_state,
    sign_revocation_cert,
)
from syke.net.keys import (
    SELF_HOST_RELAY_GUIDE_URL,
    is_relay_configured,
    load_network_config,
    load_owner_identity_if_present,
    probe_relay_write_access,
)
from syke.net.pairing import (
    PairingInvite,
    create_pairing_invite,
    host_wait_and_approve,
    joiner_request_and_finish,
)
from syke.net.peer_state import PeerStateDB
from syke.net.qr import render_terminal_qr
from syke.net.relay_ws import RelayClient, run_async
from syke.net.sync import (
    backfill_cards_to_peers,
    drain_outbox_only,
    queue_envelope_to_peers,
    sync_once,
)

console = Console()


def _format_age(ts: int, now: int) -> str:
    if ts <= 0:
        return "never"
    diff = max(0, now - ts)
    if diff < 60:
        return f"{diff}s ago"
    if diff < 3600:
        return f"{diff // 60}m ago"
    if diff < 86400:
        return f"{diff // 3600}h ago"
    return f"{diff // 86400}d ago"


def _build_peers_list_payload(
    *,
    user_id: str = DEFAULT_USER,
    allow_ipc_fallback: bool = True,
) -> dict[str, object]:
    if allow_ipc_fallback and ask_remote._network_dir_denied():
        remote_err_cls: type[BaseException] | None = None
        try:
            import syke.daemon.ipc as daemon_ipc_mod

            cand = getattr(daemon_ipc_mod, "DaemonIpcRemoteError", None)
            if isinstance(cand, type) and issubclass(cand, BaseException):
                remote_err_cls = cand
            return daemon_peer_list(user_id)
        except Exception as exc:
            if remote_err_cls is not None and isinstance(exc, remote_err_cls):
                raise RemotePeerError(
                    code="DAEMON_REJECTED",
                    message=str(exc) or "Local Syke daemon rejected peer list request.",
                    exit_code=1,
                ) from exc
            if isinstance(exc, (DaemonIpcUnavailable, DaemonIpcProtocolError, OSError)):
                raise RemotePeerError(
                    code="DAEMON_UNAVAILABLE",
                    message=f"Could not reach local Syke daemon to list peers: {exc}",
                    exit_code=EXIT_RUNTIME,
                    do_not_do="Do NOT fall back to SSH.",
                    recovery_hint="Ensure `syke setup daemon` is running on this machine.",
                ) from exc
            raise
    now = int(time.time())
    state = load_devices_state()
    ps = PeerStateDB()
    cards = {c["peer_pubkey"]: c for c in ps.list_peer_cards()}
    notes = ps.list_peer_notes(limit=200)
    notes_by_pk: dict[str, int] = {}
    for n in notes:
        pk = str(n.get("peer_pubkey") or "").lower()
        notes_by_pk[pk] = notes_by_pk.get(pk, 0) + 1

    this_dev = state.get("this_device") or {}
    revoked = state.get("revoked") or {}
    peers_out: list[dict[str, object]] = []
    for pk, info in (state.get("peers") or {}).items():
        if pk in revoked or not isinstance(info, dict):
            continue
        card = cards.get(pk) or {}
        last_seen = int(card.get("last_seen_at") or 0)
        os_name = str(info.get("os") or card.get("os_name") or "unknown")
        caps = card.get("capabilities") if isinstance(card.get("capabilities"), dict) else {}
        is_browser = any(
            m in os_name.lower()
            for m in ("browser", "ipad", "iphone", "macintel", "ios", "android")
        )
        can_ask = bool(caps.get("remote_ask", not is_browser))
        pname = str(info.get("name") or card.get("peer_name") or pk[:12])
        peers_out.append(
            {
                "name": pname,
                "pubkey": pk,
                "pubkey_prefix": pk[:12],
                "os": os_name,
                "is_admin": bool(info.get("is_admin", False)),
                "can_ask": can_ask,
                "last_seen_at": last_seen or None,
                "last_seen_human": _format_age(last_seen, now),
                "capabilities": caps,
                "cached_notes_count": notes_by_pk.get(pk, 0),
                "invoke": {
                    **({"ask": f'syke ask --on {pname} "<question>" --json'} if can_ask else {}),
                    "ping": f"syke peers ping {pname} --json",
                    "notes": f"syke peers notes --from {pname} --json",
                },
            }
        )

    return {
        "ok": True,
        "owner_pubkey": state.get("owner_pubkey") or "",
        "this_machine": {
            "name": this_dev.get("name"),
            "os": this_dev.get("os"),
            "pubkey_prefix": str(this_dev.get("pubkey") or "")[:12],
            "is_admin": has_coadmin_authority(state),
        },
        "roster_seq": int(state.get("roster_seq") or 0),
        "peers": peers_out,
        "revoked_count": len(revoked),
    }


def _render_peers_list(use_json: bool, *, user_id: str = DEFAULT_USER) -> None:
    try:
        payload = _build_peers_list_payload(user_id=user_id)
    except RemotePeerError as exc:
        if use_json:
            click.echo(
                json.dumps(
                    build_error_envelope(
                        code=exc.code,
                        message=str(exc),
                        command="syke peers --json",
                        allowed_values=exc.allowed_values,
                        do_not_do=exc.do_not_do,
                        recovery_hint=exc.recovery_hint,
                    ),
                    indent=2,
                )
            )
        else:
            console.print(f"[red]{exc}[/red]")
        raise SystemExit(exc.exit_code) from exc
    if use_json:
        click.echo(json.dumps(payload, indent=2))
        return
    me = payload["this_machine"]
    assert isinstance(me, dict)
    if me.get("name"):
        adm = r" \[co-admin]" if me.get("is_admin") else ""
        console.print(
            f"[bold]This machine:[/bold] {me.get('name')} ({me.get('os')}){adm} "
            f"[dim]({me.get('pubkey_prefix')}…)[/dim]"
        )
    peers = payload["peers"]
    assert isinstance(peers, list)
    if not peers:
        console.print(
            "[dim]No paired devices yet. Run `syke peers pair` to link another machine, "
            "phone, or browser.[/dim]"
        )
        return
    console.print("[bold]Paired devices:[/bold]")
    for p in peers:
        adm = r" \[co-admin]" if p.get("is_admin") else ""
        notes_part = f" · {p['cached_notes_count']} notes" if p.get("cached_notes_count") else ""
        seen_part = f" · seen {p['last_seen_human']}" if p.get("last_seen_at") else ""
        console.print(
            f"  • [bold]{p['name']}[/bold] ({p['os']}){adm}"
            f"[dim]{seen_part}{notes_part} · {p['pubkey_prefix']}…[/dim]"
        )
    if payload["revoked_count"]:
        console.print(f"[dim]Revoked devices: {payload['revoked_count']}[/dim]")


def _fail_pair_needs_relay(reason: str) -> NoReturn:
    console.print(f"[red]Can't pair yet:[/red] {reason}")
    console.print("Pairing needs a relay that knows your owner key. Self-host one in ~2 minutes:")
    console.print(
        "  1. [cyan]syke setup relay id[/cyan]        copy the SYKE_OWNER_PUBKEYS=<hex> line"
    )
    console.print("  2. [cyan]docker compose up -d[/cyan]       on your server, in deploy/relay")
    console.print("  3. [cyan]syke setup relay use https://relay.example.com[/cyan]")
    console.print(f"Guide: {SELF_HOST_RELAY_GUIDE_URL}")
    console.print("Then run [bold]syke peers pair[/bold] again.")
    raise SystemExit(1)


def _http_base(relay_ws_url: str) -> str:
    if relay_ws_url.startswith("wss://"):
        return "https://" + relay_ws_url[len("wss://") :]
    if relay_ws_url.startswith("ws://"):
        return "http://" + relay_ws_url[len("ws://") :]
    return relay_ws_url


def _run_pair_host(
    ctx: click.Context,
    *,
    browser: bool,
    no_admin: bool,
    relay_ws: str | None,
    ttl: int,
    show_url: bool = False,
) -> None:
    # Checked before create_pairing_invite, which writes devices.json and would make
    # every later run look configured.
    if relay_ws is None and not is_relay_configured():
        _fail_pair_needs_relay("no relay is set up on this machine.")
    try:
        invite = create_pairing_invite(
            relay_ws_override=relay_ws,
            ttl_seconds=ttl,
            allow_coadmin=(not browser and not no_admin),
        )
    except PermissionError as exc:
        console.print(f"[red]Blocked:[/red] {exc}")
        raise SystemExit(1) from exc

    owner = load_owner_identity_if_present()
    if owner is not None:
        relay_http = _http_base(invite.relay_ws).rstrip("/")
        access, detail = probe_relay_write_access(relay_http, owner)
        if access == "restricted":
            _fail_pair_needs_relay(f"{relay_http} does not accept your owner key ({detail}).")
        if access == "unreachable":
            console.print(f"[red]Can't pair yet:[/red] could not reach {relay_http} ({detail}).")
            console.print("Check the relay with: [cyan]syke setup relay check[/cyan]")
            raise SystemExit(1)

    code = invite.encode()
    net_cfg = load_network_config()

    def _try_copy_clipboard(text: str) -> bool:
        import shutil
        import subprocess

        if not sys.stdout.isatty():
            return False
        candidates: list[list[str]] = []
        if sys.platform == "darwin":
            candidates.append(["pbcopy"])
        elif sys.platform == "win32":
            candidates.append(["clip"])
        else:
            candidates.extend([["wl-copy"], ["xclip", "-selection", "clipboard"]])
        for cmd in candidates:
            if shutil.which(cmd[0]):
                try:
                    subprocess.run(cmd, input=text.encode("utf-8"), check=True, timeout=2)
                    return True
                except Exception:
                    continue
        return False

    console.print("\n[bold]Syke pairing (5-minute invite)[/bold]")
    if browser:
        url = f"{net_cfg.viewer_url}/?p={quote(code, safe='')}"
        click.echo("")
        click.echo(render_terminal_qr(url, ansi=sys.stdout.isatty()))
        click.echo("")
        console.print("  [bold]Scan with your phone, tablet, or browser:[/bold]")
        console.print(
            "    • First time? Scan this QR with your phone or tablet camera (or open the link in "
            "any desktop/mobile browser). Optional install: iOS Share → [bold]Add to Home "
            "Screen[/bold], Android browser menu → [bold]Install app[/bold], then open "
            "[bold]Syke[/bold] (auto-pairs!)."
        )
        console.print(
            "    • Already have Syke open on your device? Tap [bold]Scan pairing QR[/bold]."
        )
        if show_url:
            console.print(f"\n  [dim]URL: {url}[/dim]")
        console.print("")
    else:
        cmd_str = f"syke peers join {code}"
        copied = _try_copy_clipboard(cmd_str)
        console.print("  Run on your second machine (macOS / Linux / Windows):")
        console.print(f"\n  [bold cyan]{cmd_str}[/bold cyan]")
        if copied:
            console.print("  [green]✓[/green] [dim]Copied command to your clipboard[/dim]")
        console.print("")
    console.print(f"  Relay: [dim]{invite.relay_ws}[/dim] (encrypted mailbox)")
    if invite.allow_coadmin:
        console.print(
            "  Role:  [dim]Co-admin peer machine "
            "(can pair/revoke even when this machine is off)[/dim]"
        )
    elif browser:
        console.print("  Role:  [dim]Phone / tablet / browser device (no admin key transfer)[/dim]")
    else:
        console.print("  Role:  [dim]Standard peer device (no admin key transfer)[/dim]")
    if browser:
        console.print("  Waiting for your device to scan… (Ctrl+C to cancel)\n")
    else:
        console.print("  Waiting for the other device to join… (Ctrl+C to cancel)\n")

    def _confirm(name: str, os_name: str, sas: str) -> bool:
        console.print(f"\nIncoming pairing request from: [bold]{name}[/bold] ({os_name})")
        console.print(
            f"  Safety code: [bold yellow]{sas}[/bold yellow]  ← verify other screen matches!"
        )
        return click.confirm(f"Approve {name} as your own device?", default=False)

    try:
        res = run_async(host_wait_and_approve(invite, confirm_callback=_confirm))
    except (PermissionError, TimeoutError, KeyboardInterrupt) as exc:
        console.print(f"[yellow]{exc}[/yellow]")
        raise SystemExit(1) from exc

    user_id = (ctx.obj or {}).get("user", DEFAULT_USER)
    poke_daemon_net(user_id)

    role_label = "co-admin machine" if res.get("is_admin") else "paired device"
    console.print(
        f"\n[green]✓[/green] Paired [bold]{res['paired_name']}[/bold] "
        f"({res['paired_os']}, {role_label})! Safety code: {res['safety_code']}"
    )
    console.print("  Revocable device key issued and enrolled on your relay.")
    console.print(f"  Revoke anytime: [dim]syke peers revoke {res['paired_name']}[/dim]\n")


def _run_pair_join(
    ctx: click.Context,
    *,
    invite_code: str,
    device_name: str | None,
    no_admin: bool,
) -> None:
    try:
        invite = PairingInvite.decode(invite_code)
    except ValueError as exc:
        console.print(f"[red]Invalid invite:[/red] {exc}")
        raise SystemExit(1) from exc

    def _confirm(host_name: str, sas: str) -> bool:
        console.print(f"\nFound peer:  [bold]{host_name}[/bold]")
        console.print(
            f"Safety code: [bold yellow]{sas}[/bold yellow]  ← check {host_name} matches!"
        )
        return click.confirm(f"Approve linking this device ↔ {host_name}?", default=False)

    try:
        res = run_async(
            joiner_request_and_finish(
                invite,
                confirm_callback=_confirm,
                device_name=device_name,
                request_coadmin=not no_admin,
            )
        )
    except (PermissionError, TimeoutError, RuntimeError, KeyboardInterrupt) as exc:
        console.print(f"[red]Pairing failed:[/red] {exc}")
        raise SystemExit(1) from exc

    user_id = (ctx.obj or {}).get("user", DEFAULT_USER)
    poke_daemon_net(user_id)

    console.print(f"\n[green]✓[/green] Connected to [bold]{res['host_name']}[/bold]!")
    if res.get("is_admin"):
        console.print(
            "  • Co-admin authority enabled (can pair/revoke while other machines are shut down)."
        )
    console.print("  • Each machine keeps its own independent syke.db.")
    console.print(
        "  • Sleeping machines transmit 0 bytes; your daemon syncs automatically on wake."
    )
    from syke.cli_support.daemon_state import daemon_payload
    from syke.config import user_syke_db_path

    if not user_syke_db_path(user_id).exists() or not bool(daemon_payload().get("running")):
        console.print(
            "  • Next: run [bold]syke setup --agent[/bold] "
            "to finish setting up Syke on this machine."
        )
    console.print("")


def _run_pair_revoke(
    ctx: click.Context,
    name_or_pubkey: str,
    *,
    yes: bool = False,
    use_json: bool = False,
) -> None:
    from syke.cli_commands.share import _is_agent_environment

    if _is_agent_environment():
        human_cmd = f"syke peers revoke {name_or_pubkey}"
        err = build_error_envelope(
            command=human_cmd,
            code="HUMAN_APPROVAL_REQUIRED",
            message=(
                "Blocked: `syke peers revoke` is human-gated and requires direct "
                "human confirmation."
            ),
            recovery_hint=f"Ask the human to run `{human_cmd}` in their own terminal.",
            human_command=human_cmd,
        )
        if use_json:
            click.echo(json.dumps(err, indent=2))
        else:
            console.print(f"[red]Blocked:[/red] {err['error']['message']}")
        raise SystemExit(EXIT_HUMAN_REQUIRED)

    pre_state = load_devices_state()
    if not has_coadmin_authority(pre_state):
        msg = (
            "Revoking devices requires co-admin authority (owner.nsec). "
            "Run `syke peers revoke` from a co-admin machine."
        )
        if use_json:
            click.echo(json.dumps({"ok": False, "error": msg}, indent=2))
        else:
            console.print(f"[red]Blocked:[/red] {msg}")
        raise SystemExit(1)

    owner = load_owner_identity_if_present()
    if owner is None:
        msg = "Missing owner.nsec on this machine."
        if use_json:
            click.echo(json.dumps({"ok": False, "error": msg}, indent=2))
        else:
            console.print(f"[red]Blocked:[/red] {msg}")
        raise SystemExit(1)

    if not yes and not click.confirm(
        f"Revoke device {name_or_pubkey!r} immediately from your Syke mesh?",
        default=False,
    ):
        if use_json:
            click.echo(json.dumps({"ok": False, "cancelled": True}, indent=2))
        else:
            console.print("[dim]Cancelled.[/dim]")
        return

    try:
        revoked_pk, state = revoke_device(name_or_pubkey)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise SystemExit(1) from exc

    PeerStateDB().remove_peer(revoked_pk)
    revoked_at = int(time.time())
    rev_cert_json = sign_revocation_cert(
        owner, revoked_pubkey_hex=revoked_pk, revoked_at=revoked_at
    )
    roster_evt, _roster_body = build_roster_event(owner, state)
    save_devices_state(state)
    roster_evt_json = roster_evt.as_json()

    remaining_peers = active_peer_pubkeys(state)
    if remaining_peers:
        queue_envelope_to_peers(
            msg_type="device/revoke",
            payload={
                "revoked_pubkey": revoked_pk,
                "revoked_at": revoked_at,
                "revocation_cert_json": rev_cert_json,
            },
            target_pubkeys=remaining_peers,
            ttl_s=30 * 86400,
            priority=10,
        )
        queue_envelope_to_peers(
            msg_type="peer/roster",
            payload={"roster_event_json": roster_evt_json},
            target_pubkeys=remaining_peers,
            ttl_s=30 * 86400,
            priority=10,
        )

    try:
        allowed = [str(state["this_device"]["pubkey"]), *remaining_peers]
        allow_evt = build_allowlist_update_event(owner, allowed)
        cfg = load_network_config()

        async def _push_all() -> None:
            async with RelayClient(owner.keys, cfg.ws_relays) as rc:
                await rc.send_event(allow_evt)
                await rc.send_event(roster_evt)
            await drain_outbox_only()

        run_async(_push_all())
    except Exception as exc:
        console.print(
            f"[yellow]Revoked locally, relay push deferred to daemon outbox:[/yellow] {exc}"
        )

    user_id = (ctx.obj or {}).get("user", DEFAULT_USER)
    poke_daemon_net(user_id)
    if use_json:
        click.echo(
            json.dumps(
                {"ok": True, "revoked": name_or_pubkey, "revoked_pubkey": revoked_pk},
                indent=2,
            )
        )
        return
    console.print(f"[green]✓[/green] Revoked device {name_or_pubkey} ({revoked_pk[:12]}…).")


def _build_peer_inspect_payload(
    name_or_pubkey: str,
    *,
    user_id: str = DEFAULT_USER,
    allow_ipc_fallback: bool = True,
) -> dict[str, Any]:
    if allow_ipc_fallback and ask_remote._network_dir_denied():
        remote_err_cls: type[BaseException] | None = None
        try:
            import syke.daemon.ipc as daemon_ipc_mod
            from syke.daemon.ipc import (
                DaemonIpcProtocolError,
                DaemonIpcUnavailable,
                daemon_peer_inspect,
            )

            cand = getattr(daemon_ipc_mod, "DaemonIpcRemoteError", None)
            if isinstance(cand, type) and issubclass(cand, BaseException):
                remote_err_cls = cand

            res = daemon_peer_inspect(user_id, peer_needle=name_or_pubkey)
        except Exception as exc:
            if remote_err_cls is not None and isinstance(exc, remote_err_cls):
                raise RemotePeerError(
                    code="DAEMON_REJECTED",
                    message=str(exc) or f"Daemon rejected peer inspect for {name_or_pubkey!r}.",
                    exit_code=1,
                ) from exc
            if isinstance(
                exc, (ImportError, DaemonIpcUnavailable, DaemonIpcProtocolError, OSError)
            ):
                raise RemotePeerError(
                    code="DAEMON_UNAVAILABLE",
                    message=f"Could not reach local Syke daemon to inspect peer: {exc}",
                    exit_code=EXIT_RUNTIME,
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
                message=str(err or f"Peer inspect failed for {name_or_pubkey!r}"),
                exit_code=2,
            )
        if isinstance(res, dict) and isinstance(res.get("peer"), dict):
            return {"ok": True, **res}
        if isinstance(res, dict):
            return {"ok": True, "peer": res}
        raise RemotePeerError(
            code="DAEMON_UNAVAILABLE",
            message="Invalid peer inspect payload from local Syke daemon.",
            exit_code=4,
        )

    target = resolve_peer_target(name_or_pubkey, require_ask_capability=False)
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


def _build_peer_notes_payload(
    from_peer: str | None = None,
    *,
    limit: int = 20,
    user_id: str = DEFAULT_USER,
    allow_ipc_fallback: bool = True,
) -> dict[str, Any]:
    if allow_ipc_fallback and ask_remote._network_dir_denied():
        remote_err_cls: type[BaseException] | None = None
        try:
            import syke.daemon.ipc as daemon_ipc_mod
            from syke.daemon.ipc import (
                DaemonIpcProtocolError,
                DaemonIpcUnavailable,
                daemon_peer_notes,
            )

            cand = getattr(daemon_ipc_mod, "DaemonIpcRemoteError", None)
            if isinstance(cand, type) and issubclass(cand, BaseException):
                remote_err_cls = cand

            try:
                res = daemon_peer_notes(user_id, peer_needle=from_peer, limit=limit)
            except TypeError:
                res = daemon_peer_notes(user_id, peer_needle=from_peer)
        except Exception as exc:
            if remote_err_cls is not None and isinstance(exc, remote_err_cls):
                raise RemotePeerError(
                    code="DAEMON_REJECTED",
                    message=str(exc) or "Daemon rejected peer notes request.",
                    exit_code=1,
                ) from exc
            if isinstance(
                exc, (ImportError, DaemonIpcUnavailable, DaemonIpcProtocolError, OSError)
            ):
                raise RemotePeerError(
                    code="DAEMON_UNAVAILABLE",
                    message=f"Could not reach local Syke daemon to read peer notes: {exc}",
                    exit_code=EXIT_RUNTIME,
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
                message=str(err or "Failed to load peer notes"),
                exit_code=2,
            )
        raw_notes = res.get("notes") if isinstance(res, dict) else res
        notes = list(raw_notes)[: max(0, limit)] if isinstance(raw_notes, list) else []
        return {"ok": True, "count": len(notes), "notes": notes}

    peer_pk: str | None = None
    if from_peer:
        target = resolve_peer_target(from_peer, require_ask_capability=False)
        peer_pk = target.pubkey
    notes = PeerStateDB().list_peer_notes(peer_pubkey=peer_pk, limit=limit)
    return {"ok": True, "count": len(notes), "notes": notes}


# --- Primary Top-Level Verb: `syke peers` ---


@click.group(
    invoke_without_command=True,
    short_help="List, ping, inspect, pair, revoke, and read notes from paired devices.",
)
@click.option("--json", "use_json", is_flag=True, help="Output paired devices as JSON")
@click.pass_context
def peers(ctx: click.Context, use_json: bool) -> None:
    """Manage paired devices, read peer notes, and check live peer reachability."""
    if ctx.invoked_subcommand is None:
        user_id = (ctx.obj or {}).get("user", DEFAULT_USER)
        _render_peers_list(use_json, user_id=user_id)


@peers.command("list")
@click.option("--json", "use_json", is_flag=True, help="Output as JSON")
@click.pass_context
def peers_list(ctx: click.Context, use_json: bool) -> None:
    """List paired devices, co-admin roles, and cached peer notes."""
    user_id = (ctx.obj or {}).get("user", DEFAULT_USER)
    _render_peers_list(use_json, user_id=user_id)


@peers.command("inspect")
@click.argument("name_or_pubkey")
@click.option("--json", "use_json", is_flag=True, help="Output as JSON")
@click.pass_context
def peers_inspect(ctx: click.Context, name_or_pubkey: str, use_json: bool) -> None:
    """Inspect one paired peer's capabilities, cached notes, and exact invoke commands."""
    user_id = (ctx.obj or {}).get("user", DEFAULT_USER)
    try:
        payload = _build_peer_inspect_payload(name_or_pubkey, user_id=user_id)
    except RemotePeerError as exc:
        if use_json:
            click.echo(
                json.dumps(
                    build_error_envelope(
                        code=exc.code,
                        message=str(exc),
                        command=f"syke peers inspect {name_or_pubkey} --json",
                        allowed_values=exc.allowed_values,
                        do_not_do=exc.do_not_do,
                        recovery_hint=exc.recovery_hint,
                    ),
                    indent=2,
                )
            )
        else:
            console.print(f"[red]{exc}[/red]")
        raise SystemExit(exc.exit_code) from exc

    if use_json:
        click.echo(json.dumps(payload, indent=2))
        return
    peer = payload.get("peer") if isinstance(payload.get("peer"), dict) else {}
    pname = str(peer.get("name") or name_or_pubkey)
    pos = str(peer.get("os") or "unknown")
    adm = r" \[co-admin]" if peer.get("is_admin") else ""
    recent_notes = peer.get("recent_notes") if isinstance(peer.get("recent_notes"), list) else []
    console.print(f"[bold]{pname}[/bold] ({pos}){adm}")
    if peer.get("pubkey"):
        console.print(f"  Pubkey:   [dim]{peer['pubkey']}[/dim]")
    console.print(f"  Can ask:  {'yes' if peer.get('can_ask') else 'no'}")
    console.print(f"  Notes:    {len(recent_notes)} cached")
    if peer.get("can_ask"):
        console.print(f'  Ask now:  syke ask --on {pname} "<question>"')


@peers.command("notes")
@click.option("--from", "from_peer", default=None, help="Filter notes to one peer name")
@click.option("--limit", default=20, show_default=True, type=int, help="Max notes to return")
@click.option("--json", "use_json", is_flag=True, help="Output as JSON")
@click.pass_context
def peers_notes(ctx: click.Context, from_peer: str | None, limit: int, use_json: bool) -> None:
    """Read partitioned summary notes received from paired peers (<20ms, zero SSH)."""
    user_id = (ctx.obj or {}).get("user", DEFAULT_USER)
    try:
        payload = _build_peer_notes_payload(from_peer=from_peer, limit=limit, user_id=user_id)
    except RemotePeerError as exc:
        if use_json:
            click.echo(
                json.dumps(
                    build_error_envelope(
                        code=exc.code,
                        message=str(exc),
                        allowed_values=exc.allowed_values,
                        do_not_do=exc.do_not_do,
                        recovery_hint=exc.recovery_hint,
                    ),
                    indent=2,
                )
            )
        else:
            console.print(f"[red]{exc}[/red]")
        raise SystemExit(exc.exit_code) from exc

    notes = payload.get("notes") if isinstance(payload.get("notes"), list) else []
    if use_json:
        click.echo(json.dumps(payload, indent=2))
        return
    if not notes:
        console.print("[dim]No peer notes received yet.[/dim]")
        return
    for n in notes:
        topic_raw = str(n.get("topic") or "")
        topic = f" ({topic_raw})" if topic_raw else ""
        peer_label = n.get("peer_name", "peer")
        body = str(n.get("summary", "")).strip()
        if topic_raw.lower() in {"memex", "synthesis"} and "\n" in body:
            console.print(f"\n[bold]{peer_label}[/bold]{topic}:\n{body}")
        else:
            console.print(f"  • [bold]{peer_label}[/bold]{topic}: {body}")


@peers.command("ping")
@click.argument("name_or_pubkey", required=False)
@click.option("--timeout", "timeout_s", default=3.0, show_default=True, type=float)
@click.option("--json", "use_json", is_flag=True, help="Output as JSON")
@click.pass_context
def peers_ping(
    ctx: click.Context, name_or_pubkey: str | None, timeout_s: float, use_json: bool
) -> None:
    """Live E2EE ping-pong probe over your blind relay to see which peers are awake."""
    user_id = (ctx.obj or {}).get("user", DEFAULT_USER)
    try:
        results = ping_peers_live(
            peer_needle=name_or_pubkey,
            user_id=user_id,
            timeout_s=timeout_s,
        )
    except RemotePeerError as exc:
        if use_json:
            click.echo(
                json.dumps(
                    build_error_envelope(
                        code=exc.code,
                        message=str(exc),
                        allowed_values=exc.allowed_values,
                        do_not_do=exc.do_not_do,
                    ),
                    indent=2,
                )
            )
        else:
            console.print(f"[red]{exc}[/red]")
        raise SystemExit(exc.exit_code) from exc

    if use_json:
        click.echo(json.dumps({"ok": True, "peers": results}, indent=2))
        return
    if not results:
        console.print("[dim]No paired peers to ping.[/dim]")
        return
    for r in results:
        if r["awake"]:
            console.print(f"  [green]●[/green] [bold]{r['name']}[/bold] awake ({r['rtt_ms']}ms)")
        else:
            console.print(f"  [dim]○ {r['name']} asleep / unreachable[/dim]")


@peers.command("pair")
@click.option(
    "--browser",
    is_flag=True,
    help="Display a scannable QR code for a phone, tablet, or browser",
)
@click.option("--show-url", is_flag=True, help="Also print the raw pairing URL under the QR code")
@click.option("--no-admin", is_flag=True, help="Pair without transferring co-admin owner key")
@click.option("--relay", "relay_ws", default=None, help="Override WebSocket relay URL (wss://...)")
@click.option("--ttl", default=300, show_default=True, type=int, help="Invite expiry in seconds")
@click.pass_context
def peers_pair(
    ctx: click.Context,
    browser: bool,
    show_url: bool,
    no_admin: bool,
    relay_ws: str | None,
    ttl: int,
) -> None:
    """[Machine A — existing Syke] Create a 5-minute invite for a machine, phone, or browser."""
    _run_pair_host(
        ctx,
        browser=browser,
        no_admin=no_admin,
        relay_ws=relay_ws,
        ttl=ttl,
        show_url=show_url,
    )


@peers.command("join")
@click.argument("invite_code")
@click.option("--name", "device_name", default=None, help="Friendly name for this machine")
@click.option("--no-admin", is_flag=True, help="Join as a standard non-admin device")
@click.pass_context
def peers_join(
    ctx: click.Context, invite_code: str, device_name: str | None, no_admin: bool
) -> None:
    """[Machine B — new machine] Join an existing Syke mesh using an invite from Machine A."""
    _run_pair_join(ctx, invite_code=invite_code, device_name=device_name, no_admin=no_admin)


@peers.command("revoke")
@click.argument("name_or_pubkey")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation prompt (human terminals only)")
@click.option("--json", "use_json", is_flag=True, help="Output as JSON")
@click.pass_context
def peers_revoke(ctx: click.Context, name_or_pubkey: str, yes: bool, use_json: bool) -> None:
    """[HUMAN-GATED] Revoke a lost or unwanted device immediately (local + roster + allowlist)."""
    _run_pair_revoke(ctx, name_or_pubkey, yes=yes, use_json=use_json)


@peers.command("sync")
@click.option(
    "--backfill", is_flag=True, help="Also backfill all saved pages to every paired device"
)
@click.option("--relay", "relay_ws", default=None, help="Override WebSocket relay URL")
@click.option("--json", "use_json", is_flag=True, help="Output as JSON")
@click.pass_context
def peers_sync(ctx: click.Context, backfill: bool, relay_ws: str | None, use_json: bool) -> None:
    """Trigger an immediate encrypted sync cycle (normally automatic inside `syke setup daemon`)."""
    user_id = (ctx.obj or {}).get("user", DEFAULT_USER)
    relays = [relay_ws] if relay_ws else None
    queued_backfill = backfill_cards_to_peers() if backfill else 0
    report = run_async(sync_once(relay_urls_override=relays, user_id=user_id))
    poke_daemon_net(user_id)
    payload = {
        "ok": True,
        "backfilled_queued": queued_backfill,
        "outbox_sent": report.outbox_sent,
        "outbox_failed": report.outbox_failed,
        "applied": report.applied,
        "rejected": report.rejected,
        "cards_synced": report.cards_synced,
        "peer_notes_stored": report.peer_notes_stored,
        "asks_answered": report.asks_answered,
        "revocations_applied": report.revocations_applied,
        "rosters_applied": report.rosters_applied,
        "errors": report.errors,
    }
    if use_json:
        click.echo(json.dumps(payload, indent=2))
        return
    console.print(
        f"[green]✓[/green] Peer sync complete — sent: {report.outbox_sent}, "
        f"applied: {report.applied} (pages: {report.cards_synced}, "
        f"notes: {report.peer_notes_stored}, asks: {report.asks_answered})"
    )
