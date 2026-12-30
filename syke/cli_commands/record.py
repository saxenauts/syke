"""Record command for the Syke CLI (local-first by default; `--share` sends immediate peer note)."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import click

from syke.cli_support.render import console
from syke.config import user_control_dir
from syke.control import admit_record
from syke.spaces import SPACES_PATH, SpaceConfig, SpacesRegistry, load_spaces


def _load_spaces_registry() -> SpacesRegistry:
    home_spaces = Path.home() / ".syke" / "spaces.json"
    if home_spaces.is_file():
        return load_spaces(home=Path.home())
    if SPACES_PATH.is_file():
        return load_spaces(home=None)
    return SpacesRegistry()


def _resolve_record_space(
    space_id_opt: str | None,
) -> tuple[SpaceConfig | None, bool, SpaceConfig | None]:
    """Return ``(active_space, effective_local_only, blocking_local_only_space)``."""
    reg = _load_spaces_registry()
    cwd_path: Path | None = None
    try:
        cwd_path = Path.cwd()
    except OSError:
        env_pwd = os.environ.get("PWD", "").strip()
        if env_pwd:
            cwd_path = Path(env_pwd)
    cwd_space = reg.resolve_for_path(cwd_path) if cwd_path is not None else None

    explicit_space: SpaceConfig | None = None
    if space_id_opt is not None and space_id_opt.strip():
        explicit_space = reg.get_space(space_id_opt)
        if explicit_space is None:
            raise ValueError(f"Unknown Space {space_id_opt!r}. Run `syke setup spaces list`.")

    active_space = explicit_space or cwd_space
    blocking_space: SpaceConfig | None = None
    if explicit_space is not None and explicit_space.local_only:
        blocking_space = explicit_space
    elif cwd_space is not None and cwd_space.local_only:
        blocking_space = cwd_space
    effective_local_only = blocking_space is not None
    return active_space, effective_local_only, blocking_space


def _admit_local_record(
    control_dir: Path,
    payload: str,
    *,
    space_id: str | None = None,
    local_only: bool = False,
) -> str:
    """Call control.admit_record, preserving space and local_only isolation metadata."""
    if space_id is not None or local_only:
        return admit_record(
            control_dir,
            payload,
            space_id=space_id,
            local_only=bool(local_only),
        )
    return admit_record(control_dir, payload)


def _control_or_network_denied(user_id: str) -> bool:
    """Return True when sandboxed or ~/.syke/control or ~/.syke/network is inaccessible."""
    from syke.net import ask_remote

    if ask_remote._network_dir_denied():
        return True
    try:
        control_dir = user_control_dir(user_id)
        records_dir = control_dir / "records"
        target = records_dir if records_dir.exists() else control_dir
        if not os.access(target, os.W_OK):
            return True
    except PermissionError:
        return True
    except OSError:
        return False
    return False


def _admit_via_daemon_ipc(
    user_id: str,
    *,
    text: str,
    share: bool,
    topic: str = "record",
    space_id: str | None = None,
    local_only: bool = False,
) -> dict[str, Any]:
    """Proxy record admission over daemon IPC when running inside a sandbox."""
    remote_err_cls: type[BaseException] | None = None
    try:
        import syke.daemon.ipc as daemon_ipc_mod
        from syke.daemon.ipc import (
            DaemonIpcProtocolError,
            DaemonIpcUnavailable,
            daemon_record_admit,
        )

        cand = getattr(daemon_ipc_mod, "DaemonIpcRemoteError", None)
        if isinstance(cand, type) and issubclass(cand, BaseException):
            remote_err_cls = cand
    except ImportError as exc:
        raise RuntimeError(f"Daemon record IPC unavailable: {exc}") from exc

    try:
        kwargs: dict[str, Any] = {"text": text, "share": share}
        if topic and topic != "record":
            kwargs["topic"] = topic
        if space_id is not None:
            kwargs["space_id"] = space_id
        if local_only:
            kwargs["local_only"] = True
        res = daemon_record_admit(user_id, **kwargs)
    except Exception as exc:
        if remote_err_cls is not None and isinstance(exc, remote_err_cls):
            raise RuntimeError(str(exc) or "Daemon record admission rejected") from exc
        if isinstance(exc, (DaemonIpcUnavailable, DaemonIpcProtocolError, OSError)):
            raise RuntimeError(f"Could not reach local Syke daemon to record note: {exc}") from exc
        raise

    if not isinstance(res, dict) or res.get("ok") is False:
        err = res.get("error") if isinstance(res, dict) else "Invalid daemon response"
        raise RuntimeError(str(err or "Daemon record admission failed"))
    return res


def _share_note_to_peers(user_id: str, text: str, topic: str) -> int:
    """Queue a 1-hop anti-echo `peer/note` to active peers and wake daemon or drain outbox."""
    from syke.daemon.ipc import daemon_ipc_status, poke_daemon_net
    from syke.net.devices import (
        active_peer_pubkeys,
        load_devices_state,
        load_or_create_device_identity,
    )
    from syke.net.sync import drain_outbox_only, queue_envelope_to_peers

    state = load_devices_state()
    peers = active_peer_pubkeys(state)
    if not peers:
        return 0
    dev = load_or_create_device_identity()
    queued = queue_envelope_to_peers(
        msg_type="peer/note",
        payload={
            "topic": topic or "record",
            "summary": text.strip()[:16000],
            "origin_device": dev.pubkey_hex,
            "no_rebroadcast": True,
        },
        target_pubkeys=peers,
        ttl_s=14 * 86400,
        hop_count=1,
        priority=30,
    )
    if queued:
        if daemon_ipc_status(user_id).get("ok"):
            poke_daemon_net(user_id)
        else:
            from syke.net.relay_ws import run_async

            try:
                run_async(asyncio.wait_for(drain_outbox_only(), timeout=5.0))
            except Exception:
                pass
    return len(queued)


@click.command(short_help="Save a durable note locally (add --share to notify peers now).")
@click.argument("text", required=False)
@click.option(
    "--share",
    "share_peers",
    is_flag=True,
    help="Also send this note immediately as a 1-hop encrypted peer/note to paired machines",
)
@click.option(
    "--topic",
    default="record",
    show_default=True,
    help="Short topic label when using --share",
)
@click.option(
    "--space",
    "space_id_opt",
    default=None,
    help="Optional Space ID for this record (defaults to matching current working directory)",
)
@click.option(
    "--input-format",
    type=click.Choice(["text", "json", "jsonl"]),
    default="text",
    help="Explicitly validate input as text, json, or jsonl",
)
@click.option(
    "--json",
    "use_json",
    is_flag=True,
    help="Output structured JSON receipt (works with both plain text and JSON payloads)",
)
@click.option(
    "--jsonl",
    "use_jsonl",
    is_flag=True,
    help="Validate stdin as newline-delimited JSON records",
)
@click.pass_context
def record(
    ctx: click.Context,
    text: str | None,
    share_peers: bool,
    topic: str,
    space_id_opt: str | None,
    input_format: str,
    use_json: bool,
    use_jsonl: bool,
) -> None:
    """Save an observation, decision, or milestone to local Syke.

    Stays local by default; synthesis shares compact summaries later.
    Pass --share to immediately send a 1-hop note to your paired machines.
    """
    user_id = ctx.obj["user"]

    try:
        active_space, effective_local_only, blocking_space = _resolve_record_space(space_id_opt)
    except ValueError as exc:
        if use_json:
            click.echo(json.dumps({"ok": False, "error": str(exc)}))
        else:
            console.print(f"[red]Error:[/red] {exc}")
        raise SystemExit(1) from exc

    active_space_id = active_space.id if active_space is not None else None

    if share_peers and effective_local_only:
        blocked_id = (
            blocking_space.id if blocking_space is not None else (active_space_id or "local_only")
        )
        err_msg = (
            f"Refusing `syke record --share` inside local_only Space {blocked_id!r}. "
            "Omit --share to record strictly locally."
        )
        if use_json:
            click.echo(
                json.dumps(
                    {
                        "ok": False,
                        "error": err_msg,
                        "space_id": blocked_id,
                        "local_only": True,
                    }
                )
            )
        else:
            console.print(f"[red]Blocked:[/red] {err_msg}")
        raise SystemExit(1)

    use_ipc = _control_or_network_denied(user_id)

    if use_jsonl or input_format == "jsonl":
        if not sys.stdin.isatty():
            lines = sys.stdin.read().strip().splitlines()
        elif text:
            lines = text.strip().splitlines()
        else:
            raise click.UsageError("--jsonl requires piped input or text argument")

        parsed_lines: list[str] = []
        for i, line in enumerate(lines):
            line = line.strip()
            if not line:
                continue
            try:
                json.loads(line)
            except json.JSONDecodeError as e:
                raise click.UsageError(f"Line {i + 1}: invalid JSON — {e}") from None
            parsed_lines.append(line)

        record_ids: list[str] = []
        peers_notified = 0
        if use_ipc:
            try:
                for line in parsed_lines:
                    res = _admit_via_daemon_ipc(
                        user_id,
                        text=line,
                        share=share_peers,
                        topic=topic,
                        space_id=active_space_id,
                        local_only=effective_local_only,
                    )
                    record_ids.append(str(res.get("record_id") or res.get("id") or ""))
                    peers_notified = max(peers_notified, int(res.get("peers_notified") or 0))
            except RuntimeError as exc:
                if use_json:
                    click.echo(json.dumps({"ok": False, "error": str(exc)}))
                else:
                    console.print(f"[red]Error:[/red] {exc}")
                raise SystemExit(1) from exc
        else:
            try:
                control_dir = user_control_dir(user_id)
                for line in parsed_lines:
                    rec_id = _admit_local_record(
                        control_dir,
                        line,
                        space_id=active_space_id,
                        local_only=effective_local_only,
                    )
                    record_ids.append(rec_id)
                    if share_peers:
                        peers_notified = max(
                            peers_notified, _share_note_to_peers(user_id, line, topic)
                        )
            except PermissionError:
                try:
                    for line in parsed_lines[len(record_ids) :]:
                        res = _admit_via_daemon_ipc(
                            user_id,
                            text=line,
                            share=share_peers,
                            topic=topic,
                            space_id=active_space_id,
                            local_only=effective_local_only,
                        )
                        record_ids.append(str(res.get("record_id") or res.get("id") or ""))
                        peers_notified = max(peers_notified, int(res.get("peers_notified") or 0))
                except RuntimeError as exc:
                    if use_json:
                        click.echo(json.dumps({"ok": False, "error": str(exc)}))
                    else:
                        console.print(f"[red]Error:[/red] {exc}")
                    raise SystemExit(1) from exc

        if use_json:
            jsonl_out: dict[str, Any] = {
                "ok": True,
                "accepted": len(record_ids),
                "record_ids": record_ids,
            }
            if active_space_id is not None:
                jsonl_out["space_id"] = active_space_id
                jsonl_out["local_only"] = effective_local_only
            if share_peers:
                jsonl_out["shared"] = True
                jsonl_out["peers_notified"] = peers_notified
            click.echo(json.dumps(jsonl_out))
            return
        if share_peers and peers_notified > 0:
            console.print(
                f"Accepted [green]{len(record_ids)}[/green] records "
                f"[dim](shared with {peers_notified} peer(s))[/dim]"
            )
        else:
            console.print(f"Accepted [green]{len(record_ids)}[/green] records")
        return

    content = text or (sys.stdin.read().strip() if not sys.stdin.isatty() else "")
    if not content:
        raise click.UsageError("Nothing to record. Pass text as argument or pipe stdin.")

    if input_format == "json":
        try:
            json.loads(content)
        except json.JSONDecodeError as e:
            raise click.UsageError(f"Invalid JSON: {e}") from None

    if use_ipc:
        try:
            res = _admit_via_daemon_ipc(
                user_id,
                text=content,
                share=share_peers,
                topic=topic,
                space_id=active_space_id,
                local_only=effective_local_only,
            )
        except RuntimeError as exc:
            if use_json:
                click.echo(json.dumps({"ok": False, "error": str(exc)}))
            else:
                console.print(f"[red]Error:[/red] {exc}")
            raise SystemExit(1) from exc
        record_id = str(res.get("record_id") or res.get("id") or "")
        peers_notified = int(res.get("peers_notified") or 0)
    else:
        try:
            control_dir = user_control_dir(user_id)
            record_id = _admit_local_record(
                control_dir,
                content,
                space_id=active_space_id,
                local_only=effective_local_only,
            )
            peers_notified = _share_note_to_peers(user_id, content, topic) if share_peers else 0
        except PermissionError:
            try:
                res = _admit_via_daemon_ipc(
                    user_id,
                    text=content,
                    share=share_peers,
                    topic=topic,
                    space_id=active_space_id,
                    local_only=effective_local_only,
                )
            except RuntimeError as exc:
                if use_json:
                    click.echo(json.dumps({"ok": False, "error": str(exc)}))
                else:
                    console.print(f"[red]Error:[/red] {exc}")
                raise SystemExit(1) from exc
            record_id = str(res.get("record_id") or res.get("id") or "")
            peers_notified = int(res.get("peers_notified") or 0)

    if use_json:
        json_out: dict[str, Any] = {
            "ok": True,
            "record_id": record_id,
            "shared": share_peers,
            "peers_notified": peers_notified,
        }
        if active_space_id is not None:
            json_out["space_id"] = active_space_id
            json_out["local_only"] = effective_local_only
        click.echo(json.dumps(json_out))
        return

    if share_peers and peers_notified > 0:
        console.print(
            f"Record accepted. [dim]({record_id} · shared with {peers_notified} peer(s))[/dim]"
        )
    else:
        console.print(f"Record accepted. [dim]({record_id})[/dim]")
