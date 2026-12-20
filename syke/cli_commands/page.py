"""CLI commands for saving and viewing in-place private HTML pages across your devices."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import socket
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import click
from rich.console import Console

from syke.cli_support.exit_codes import EXIT_HUMAN_REQUIRED, build_error_envelope
from syke.config import DEFAULT_USER
from syke.daemon.ipc import poke_daemon_net
from syke.net import ask_remote
from syke.net.blossom import BlossomClient, BlossomError
from syke.net.crypto import encrypt_html_blob
from syke.net.keys import (
    DEFAULT_RELAY_URL,
    SELF_HOST_RELAY_GUIDE_URL,
    is_relay_configured,
    load_active_upload_identity,
    load_network_config,
)
from syke.net.outbox import NetOutboxDB
from syke.net.sync import drain_outbox_only, queue_envelope_to_peers
from syke.pages.bundle import BundleResult, bundle_html_file
from syke.pages.safe_reader import SafeReadError, SecretLeakError
from syke.pages.store import (
    load_pins,
    remove_pin,
    update_pin_if_unchanged,
    upsert_pin,
    write_local_page_html,
)
from syke.spaces import SPACES_PATH, has_symlink_component, resolve_space_for_path

log = logging.getLogger(__name__)
console = Console()

_TTL_RE = re.compile(r"^(\d+)\s*([smhd])$", re.IGNORECASE)
_AGENT_ENV_MARKERS = (
    "CLAUDECODE",
    "ANTIGRAVITY_LS_ADDRESS",
    "ANTIGRAVITY_CLI_ALIAS",
    "CODEX_SANDBOX",
    "CODEX_CI",
    "PI_AGENT_SESSION",
    "SYKE_AGENT_ENV",
)


def _is_agent_env() -> bool:
    if any(os.environ.get(var) for var in _AGENT_ENV_MARKERS):
        return True
    return not sys.stdin.isatty()


def parse_ttl_seconds(raw: str, *, default_days: int = 30) -> int:
    text = raw.strip()
    if not text:
        return default_days * 86400
    m = _TTL_RE.match(text)
    if not m:
        raise click.BadParameter(f"Invalid TTL {raw!r}; use e.g. 24h, 7d, 30d")
    val = int(m.group(1))
    unit = m.group(2).lower()
    mult = {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
    return max(3600, min(90 * 86400, val * mult))


def _relay_host_param(relay_url: str) -> str:
    parsed = urlsplit(relay_url)
    if parsed.scheme == "http":
        return relay_url.rstrip("/")
    return parsed.netloc or relay_url


_SECRET_RESPONSE_KEYS = frozenset({"key", "key_b64", "key_b64url", "direct_key_url"})
_NO_RELAY_NOTE = (
    "Saved on this machine only because no relay is set up yet. To open it on your phone or "
    f"other machines, run `syke setup relay id` and follow {SELF_HOST_RELAY_GUIDE_URL}"
)


def _stays_on_this_machine(pin: dict[str, object]) -> bool:
    """Local-only Space pages and pages still waiting for a relay never touch Blossom."""
    return bool(pin.get("local_only") or pin.get("relay_pending"))


def _clean_device_name(*, home: Path | None = None) -> str:
    """Resolve clean device name from devices.json, falling back to stripped hostname."""
    try:
        base = (home or Path.home()).expanduser().resolve()
        devices_path = base / ".syke" / "network" / "devices.json"
        if devices_path.is_file():
            raw = json.loads(devices_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                this_dev = raw.get("this_device")
                if isinstance(this_dev, dict):
                    name = " ".join(str(this_dev.get("name") or "").split()).strip()[:64]
                    if name:
                        return name
    except (OSError, ValueError, TypeError):
        pass
    try:
        host = socket.gethostname().split(".")[0].strip()
        if host:
            return host
    except OSError:
        pass
    return "this-machine"


def _normalize_source_machine(raw: object, *, home: Path | None = None) -> str:
    text = str(raw or "").strip()
    if not text:
        return _clean_device_name(home=home)
    if text.lower().endswith(".local") and len(text) > 6:
        return text[:-6]
    return text


def _local_page_url(page_id: str | None = None) -> str | None:
    from syke import config as syke_config

    if not syke_config.WEB_ENABLED:
        return None
    base = f"http://127.0.0.1:{syke_config.WEB_PORT}"
    if page_id:
        return f"{base}/#page={page_id}"
    return f"{base}/"


def _resolve_space_for_path(path: str | Path | None, *, home: Path | None = None):
    if not path:
        return None
    if home is not None:
        return resolve_space_for_path(path, home=home)
    home_spaces = Path.home() / ".syke" / "spaces.json"
    if home_spaces.is_file():
        return resolve_space_for_path(path, home=Path.home())
    if SPACES_PATH.is_file():
        return resolve_space_for_path(path, home=None)
    return None


def _resolve_page_space_isolation(
    file_path: Path,
    *,
    home: Path | None = None,
) -> tuple[object | None, bool, bool]:
    """Return ``(space_config, is_local_only, has_symlink)`` for ``file_path``."""
    raw_sp = _resolve_space_for_path(file_path, home=home)
    real_path = Path(os.path.realpath(os.path.expanduser(str(file_path))))
    real_sp = _resolve_space_for_path(real_path, home=home)
    symlink_hit = has_symlink_component(file_path)

    selected = real_sp or raw_sp
    if raw_sp is not None and raw_sp.local_only:
        selected = raw_sp
    if real_sp is not None and real_sp.local_only:
        selected = real_sp
    is_local_only = bool(selected is not None and selected.local_only)
    return selected, is_local_only, symlink_hit


def _save_local_only_page(
    *,
    bundled: BundleResult,
    space_id: str | None,
    ttl_s: int,
    use_json: bool,
    relay_pending_reason: str | None = None,
) -> None:
    """Persist a page strictly on loopback (zero Blossom or peer sync).

    Space walls mark the pin ``local_only``, which the pin store keeps forever. A page kept
    local only because no relay accepts this machine is marked ``relay_pending`` instead, so
    saving it again after `syke setup relay use` uploads it.
    """
    from syke import config as syke_config

    relay_pending = relay_pending_reason is not None
    now = int(time.time())
    sha256 = hashlib.sha256(bundled.html.encode("utf-8")).hexdigest()
    existing = [p for p in load_pins() if p.get("source_path") == str(bundled.source_path)]
    prev_rev = int(existing[0].get("page_rev") or 0) if existing else 0
    page_id = str(existing[0].get("id") or "").strip() if existing else ""
    if not page_id:
        page_id = sha256[:12]
    page_rev = prev_rev + 1
    first_created_at = int(existing[0].get("created_at") or now) if existing else now
    resolved_space_id = (
        space_id
        or bundled.space_id
        or (str(existing[0].get("space_id") or "").strip() or None if existing else None)
    )
    try:
        source_mtime_ns = bundled.source_path.stat().st_mtime_ns
    except OSError:
        source_mtime_ns = 0

    local_html_path = write_local_page_html(page_id, bundled.html)
    local_url = f"http://127.0.0.1:{syke_config.WEB_PORT}/#page={page_id}"

    record: dict[str, object] = {
        "id": page_id,
        "page_rev": page_rev,
        "title": bundled.title,
        "source_path": str(bundled.source_path),
        "source_mtime_ns": source_mtime_ns,
        "source_machine": _clean_device_name(),
        "sha256": sha256,
        "viewer_url": f"#page={page_id}",
        "local_html_path": str(local_html_path),
        "plaintext_bytes": bundled.bundled_bytes,
        "ciphertext_bytes": 0,
        "inlined_local_assets": bundled.inlined_local_assets,
        "inlined_external_fonts": 0,
        "inline_external_fonts": False,
        "created_at": first_created_at,
        "updated_at": now,
        "expires_at": now + ttl_s,
    }
    record["relay_pending" if relay_pending else "local_only"] = True
    if resolved_space_id:
        record["space_id"] = resolved_space_id
    upsert_pin(record, space_id=resolved_space_id, local_only=not relay_pending)

    local_summary: dict[str, object] = {
        "ok": True,
        "id": page_id,
        "page_rev": page_rev,
        "title": bundled.title,
        "source_path": str(bundled.source_path),
        "sha256": sha256,
        "space_id": resolved_space_id,
        "local_html_path": str(local_html_path),
        "local_url": local_url,
        "plaintext_bytes": bundled.bundled_bytes,
        "expires_at": now + ttl_s,
        "warnings": list(bundled.warnings),
    }
    if relay_pending:
        local_summary["relay_pending"] = True
        local_summary["note"] = relay_pending_reason
    else:
        local_summary["local_only"] = True

    if use_json:
        click.echo(json.dumps(local_summary, indent=2))
        return

    if relay_pending:
        console.print(
            f"[green]✓[/green] Saved [bold]{bundled.title}[/bold] (id: {page_id}) on this machine"
        )
        console.print(f"  Original file untouched: [dim]{bundled.source_path}[/dim]")
        console.print(f"  Open here:               {local_url}")
        console.print(f"  [yellow]note:[/yellow] {relay_pending_reason}")
    else:
        space_tag = (
            f" [local_only space: {resolved_space_id}]" if resolved_space_id else " [local_only]"
        )
        console.print(
            f"[green]✓[/green] Saved [bold]{bundled.title}[/bold] (id: {page_id}){space_tag}"
        )
        console.print(f"  Original file untouched: [dim]{bundled.source_path}[/dim]")
        console.print(f"  Stored locally only:     [dim]{local_html_path}[/dim]")
        console.print(f"  Open here (local only):  {local_url}")
    for w in bundled.warnings:
        console.print(f"  [yellow]note:[/yellow] {w}")


def _execute_page_save(
    *,
    file_path: Path,
    title: str | None,
    ttl: str,
    relay_override: str | None,
    no_fonts: bool,
    direct_key: bool,
    use_json: bool,
    user_id: str = DEFAULT_USER,
    allow_ipc_fallback: bool = True,
) -> None:
    sandboxed = ask_remote._network_dir_denied()

    # Decision 3B + Hard Safety Wall: --direct-key is strictly human-only and NEVER allowed
    # inside agent harnesses or sandboxes (and NEVER proxied over daemon IPC!).
    if direct_key and (_is_agent_env() or sandboxed):
        if use_json:
            env = build_error_envelope(
                code="HUMAN_APPROVAL_REQUIRED",
                message="--direct-key prints an unlock key in the URL and is human-only.",
                command=f"syke page save {file_path} --json",
                do_not_do="Agents must never pass --direct-key; use default key-free `#page=<id>`.",
                recovery_hint="Rerun without `--direct-key` for an agent-safe `#page=<id>` link.",
                corrected_command=f"syke page save {file_path} --json",
            )
            click.echo(json.dumps(env, indent=2))
        else:
            console.print(
                "[red]Blocked:[/red] `--direct-key` is human-only. "
                "Omit `--direct-key` for a safe `#page=<id>` link."
            )
        raise SystemExit(EXIT_HUMAN_REQUIRED)

    ttl_s = parse_ttl_seconds(ttl, default_days=30)

    matched_space, is_local_only, _symlink_hit = _resolve_page_space_isolation(file_path)
    matched_space_id = getattr(matched_space, "id", None) if matched_space is not None else None

    # Monotonic check: if an existing pin for this file is already local_only, never downgrade!
    if not sandboxed:
        try:
            cand_paths = {
                str(file_path.expanduser()),
                os.path.abspath(os.path.expanduser(str(file_path))),
                os.path.realpath(os.path.expanduser(str(file_path))),
            }
            for pin in load_pins():
                if str(pin.get("source_path") or "") in cand_paths and pin.get("local_only"):
                    is_local_only = True
                    if not matched_space_id and pin.get("space_id"):
                        matched_space_id = str(pin.get("space_id"))
                    break
        except OSError:
            pass

    if is_local_only and direct_key:
        err_msg = "Blocked: `--direct-key` / cloud upload is forbidden for local_only Space pages."
        if use_json:
            click.echo(
                json.dumps(
                    {
                        "ok": False,
                        "error": err_msg,
                        "local_only": True,
                        "space_id": matched_space_id,
                    }
                )
            )
        else:
            console.print(f"[red]Blocked:[/red] {err_msg}")
        raise SystemExit(1)

    if allow_ipc_fallback and sandboxed:
        if direct_key:  # Defense-in-depth wall: never proxy --direct-key over IPC
            raise SystemExit(EXIT_HUMAN_REQUIRED)
        if is_local_only:
            err_msg = (
                f"Refusing cloud IPC upload for local_only Space "
                f"{matched_space_id or 'local'} page: {file_path}"
            )
            if use_json:
                click.echo(
                    json.dumps(
                        {
                            "ok": False,
                            "error": err_msg,
                            "local_only": True,
                            "space_id": matched_space_id,
                        }
                    )
                )
            else:
                console.print(f"[red]Blocked:[/red] {err_msg}")
            raise SystemExit(1)
        expanded_path = file_path.expanduser()
        if expanded_path.is_symlink():
            err_msg = f"Refusing symlinked HTML entrypoint: {expanded_path}"
            if use_json:
                click.echo(json.dumps({"ok": False, "error": err_msg}))
            else:
                console.print(f"[red]Blocked:[/red] {err_msg}")
            raise SystemExit(1)
        ttl_days = max(1, (ttl_s + 86399) // 86400)
        abs_path = os.path.abspath(os.path.expanduser(str(file_path)))
        remote_err_cls: type[BaseException] | None = None
        try:
            import syke.daemon.ipc as daemon_ipc_mod
            from syke.daemon.ipc import (
                DaemonIpcProtocolError,
                DaemonIpcUnavailable,
                daemon_page_save,
            )

            cand_remote = getattr(daemon_ipc_mod, "DaemonIpcRemoteError", None)
            if isinstance(cand_remote, type) and issubclass(cand_remote, BaseException):
                remote_err_cls = cand_remote

            if no_fonts:
                try:
                    ipc_res = daemon_page_save(
                        user_id,
                        path=abs_path,
                        title=title,
                        ttl_days=ttl_days,
                        no_fonts=True,
                    )
                except TypeError:
                    ipc_res = daemon_page_save(
                        user_id,
                        path=abs_path,
                        title=title,
                        ttl_days=ttl_days,
                    )
            else:
                ipc_res = daemon_page_save(
                    user_id,
                    path=abs_path,
                    title=title,
                    ttl_days=ttl_days,
                )
        except Exception as exc:
            if remote_err_cls is not None and isinstance(exc, remote_err_cls):
                err_msg = str(exc) or "Page save rejected by local Syke daemon"
                if use_json:
                    click.echo(json.dumps({"ok": False, "error": err_msg}))
                else:
                    console.print(f"[red]Blocked:[/red] {err_msg}")
                raise SystemExit(1) from exc
            if isinstance(
                exc, (ImportError, DaemonIpcUnavailable, DaemonIpcProtocolError, OSError)
            ):
                err_msg = f"Could not reach local Syke daemon to save page: {exc}"
                if use_json:
                    click.echo(json.dumps({"ok": False, "error": err_msg}))
                else:
                    console.print(f"[red]Blocked:[/red] {err_msg}")
                raise SystemExit(1) from exc
            raise

        if not isinstance(ipc_res, dict) or ipc_res.get("ok") is False:
            err_msg = str(
                (ipc_res.get("error") if isinstance(ipc_res, dict) else None) or "Page save failed"
            )
            if use_json:
                click.echo(json.dumps({"ok": False, "error": err_msg}))
            else:
                console.print(f"[red]Blocked:[/red] {err_msg}")
            raise SystemExit(1)

        safe_summary: dict[str, object] = {
            k: v for k, v in ipc_res.items() if k not in _SECRET_RESPONSE_KEYS
        }
        safe_summary["ok"] = True
        saved_id = str(safe_summary.get("id") or "")
        if saved_id and "local_url" not in safe_summary:
            local_url = _local_page_url(saved_id)
            if local_url:
                safe_summary["local_url"] = local_url
        if use_json:
            click.echo(json.dumps(safe_summary, indent=2))
            return

        saved_title = str(safe_summary.get("title") or file_path.stem)
        saved_url = str(safe_summary.get("page_url") or "")
        saved_local_url = str(safe_summary.get("local_url") or "")
        saved_src = str(safe_summary.get("source_path") or abs_path)
        console.print(f"[green]✓[/green] Saved [bold]{saved_title}[/bold] (id: {saved_id})")
        console.print(f"  Original file untouched: [dim]{saved_src}[/dim]")
        if saved_local_url:
            console.print(f"  Open here:        {saved_local_url}")
        if saved_url:
            console.print(f"  Open any device:  {saved_url}  [dim](expires in {ttl})[/dim]")
        raw_warnings = safe_summary.get("warnings")
        if isinstance(raw_warnings, list):
            for w in raw_warnings:
                console.print(f"  [yellow]note:[/yellow] {w}")
        return

    try:
        bundled = bundle_html_file(
            file_path,
            title=title,
            inline_external_fonts=(not no_fonts) and (not is_local_only),
        )
    except (SafeReadError, SecretLeakError, ValueError) as exc:
        if use_json:
            click.echo(json.dumps({"ok": False, "error": str(exc)}))
        else:
            console.print(f"[red]Blocked:[/red] {exc}")
        raise SystemExit(1) from exc

    existing = [p for p in load_pins() if p.get("source_path") == str(bundled.source_path)]
    if bundled.local_only or (existing and existing[0].get("local_only")):
        is_local_only = True
        if not matched_space_id:
            matched_space_id = bundled.space_id or (
                str(existing[0].get("space_id") or "").strip() or None if existing else None
            )

    if is_local_only:
        if direct_key:
            err_msg = (
                "Blocked: `--direct-key` / cloud upload is forbidden for local_only Space pages."
            )
            if use_json:
                click.echo(
                    json.dumps(
                        {
                            "ok": False,
                            "error": err_msg,
                            "local_only": True,
                            "space_id": matched_space_id,
                        }
                    )
                )
            else:
                console.print(f"[red]Blocked:[/red] {err_msg}")
            raise SystemExit(1)
        _save_local_only_page(
            bundled=bundled,
            space_id=matched_space_id,
            ttl_s=ttl_s,
            use_json=use_json,
        )
        return

    net_cfg = load_network_config()
    relay_url = (relay_override or net_cfg.relay_url).rstrip("/")
    # --direct-key asks for a cross-device link, so it must reach a relay or fail loudly.
    may_stay_local = not direct_key and relay_override is None
    if may_stay_local and not is_relay_configured():
        _save_local_only_page(
            bundled=bundled,
            space_id=matched_space_id,
            ttl_s=ttl_s,
            use_json=use_json,
            relay_pending_reason=_NO_RELAY_NOTE,
        )
        return

    identity = load_active_upload_identity()
    machine_name = _clean_device_name()
    source_ref = f"{machine_name}://{bundled.source_path.name}"
    encrypted = encrypt_html_blob(
        bundled.html,
        title=bundled.title,
        source_ref=source_ref,
    )

    client = BlossomClient(relay_url)
    try:
        receipt = client.upload_blob(identity, encrypted.ciphertext, ttl_seconds=ttl_s)
    except BlossomError as exc:
        err_text = str(exc)
        err_lower = err_text.lower()
        is_allowlist_err = (
            "403" in err_lower or "restricted" in err_lower or "forbidden" in err_lower
        )
        if is_allowlist_err and may_stay_local and relay_url == DEFAULT_RELAY_URL:
            _save_local_only_page(
                bundled=bundled,
                space_id=matched_space_id,
                ttl_s=ttl_s,
                use_json=use_json,
                relay_pending_reason=(
                    f"Saved on this machine only: {relay_url} does not accept this machine's "
                    "key. To open it on your phone or other machines, self-host a relay: "
                    f"run `syke setup relay id` and follow {SELF_HOST_RELAY_GUIDE_URL}"
                ),
            )
            return
        allowlist_hint = (
            "This relay uses an owner pubkey allowlist and your key is not enrolled yet. "
            "Run `syke setup relay id`, add SYKE_OWNER_PUBKEYS=<hex> to your relay's .env, "
            f"then `syke setup relay use <url>`. Guide: {SELF_HOST_RELAY_GUIDE_URL}"
        )
        if use_json:
            err_payload: dict[str, object] = {
                "ok": False,
                "error": err_text,
                "pubkey": identity.pubkey_hex,
            }
            if is_allowlist_err:
                err_payload["hint"] = allowlist_hint
            click.echo(json.dumps(err_payload))
        else:
            console.print(f"[red]Upload failed:[/red] {err_text}")
            console.print(f"  Your Syke pubkey: [dim]{identity.pubkey_hex}[/dim]")
            if is_allowlist_err:
                console.print(
                    f"  [yellow]Hint:[/yellow] {relay_url} uses an owner pubkey allowlist "
                    "and your key is not enrolled yet."
                )
                console.print(
                    "  Run [cyan]syke setup relay id[/cyan], add SYKE_OWNER_PUBKEYS=<hex> to "
                    "your relay's .env, then run:"
                )
                console.print("    [cyan]syke setup relay use <url>[/cyan]")
                console.print(f"  Guide: {SELF_HOST_RELAY_GUIDE_URL}")
        raise SystemExit(1) from exc

    now = int(time.time())
    prev_rev = int(existing[0].get("page_rev") or 0) if existing else 0
    # Preserve stable page_id across edits of the same file so `#page=<id>` always loads latest!
    page_id = str(existing[0].get("id") or "").strip() if existing else ""
    if not page_id:
        page_id = receipt.sha256[:12]
    page_rev = prev_rev + 1
    first_created_at = int(existing[0].get("created_at") or now) if existing else now
    try:
        source_mtime_ns = bundled.source_path.stat().st_mtime_ns
    except OSError:
        source_mtime_ns = 0

    record = {
        "id": page_id,
        "page_rev": page_rev,
        "title": bundled.title,
        "source_path": str(bundled.source_path),
        "source_mtime_ns": source_mtime_ns,
        "source_machine": machine_name,
        "sha256": receipt.sha256,
        "relay_url": relay_url,
        "viewer_url": net_cfg.viewer_url,
        "plaintext_bytes": bundled.bundled_bytes,
        "ciphertext_bytes": receipt.size,
        "inlined_local_assets": bundled.inlined_local_assets,
        "inlined_external_fonts": bundled.inlined_external_fonts,
        "inline_external_fonts": not no_fonts,
        "created_at": first_created_at,
        "updated_at": now,
        "expires_at": now + ttl_s,
        # Stored strictly in local 0600 pins.json — NEVER printed by default!
        "key_b64url": encrypted.key_b64url,
    }
    upsert_pin(record, space_id=bundled.space_id or matched_space_id, local_only=False)

    queued_ids = queue_envelope_to_peers(
        msg_type="page/card",
        payload={
            "card_id": page_id,
            "page_rev": page_rev,
            "title": bundled.title,
            "source_machine": machine_name,
            "source_ref": source_ref,
            "sha256": receipt.sha256,
            "relay_url": relay_url,
            "key_b64url": encrypted.key_b64url,
            "cached": True,
            "expires_at": now + ttl_s,
        },
        ttl_s=ttl_s,
    )
    if queued_ids:
        from syke.net.relay_ws import run_async

        try:
            run_async(asyncio.wait_for(drain_outbox_only(), timeout=6.0))
        except Exception:
            pass
        poke_daemon_net(user_id)

    page_url = f"{net_cfg.viewer_url}/#page={page_id}"
    local_url = _local_page_url(page_id)
    public_summary: dict[str, object] = {
        "ok": True,
        "id": page_id,
        "page_rev": page_rev,
        "title": bundled.title,
        "source_path": str(bundled.source_path),
        "sha256": receipt.sha256,
        "relay_url": relay_url,
        "page_url": page_url,
        "plaintext_bytes": bundled.bundled_bytes,
        "ciphertext_bytes": receipt.size,
        "expires_at": now + ttl_s,
        "warnings": list(bundled.warnings),
    }
    if local_url:
        public_summary["local_url"] = local_url
    if direct_key:
        r_param = _relay_host_param(relay_url)
        public_summary["direct_key_url"] = (
            f"{net_cfg.viewer_url}/#b={receipt.sha256}&r={r_param}&k={encrypted.key_b64url}"
        )

    if use_json:
        click.echo(json.dumps(public_summary, indent=2))
        return

    console.print(f"[green]✓[/green] Saved [bold]{bundled.title}[/bold] (id: {page_id})")
    console.print(f"  Original file untouched: [dim]{bundled.source_path}[/dim]")
    console.print(
        f"  Bundled & encrypted: {bundled.bundled_bytes // 1024} KB → "
        f"{receipt.size // 1024} KB ({bundled.inlined_local_assets} local assets, "
        f"{bundled.inlined_external_fonts} fonts)"
    )
    if local_url:
        console.print(f"  Open here:        {local_url}")
    console.print(f"  Open any device:  {page_url}  [dim](expires in {ttl})[/dim]")
    if direct_key:
        console.print(f"  Direct-key link (personal): {public_summary['direct_key_url']}")
    for w in bundled.warnings:
        console.print(f"  [yellow]note:[/yellow] {w}")


def refresh_modified_saved_pages(
    *,
    home: Path | None = None,
    debounce_s: float = 10.0,
) -> int:
    """Re-bundle and re-sync already-tracked pins.json pages whose source file changed on disk.

    Strict scope: ONLY inspects existing non-expired entries in ~/.syke/network/pins.json.
    Never discovers new files. Preserves the same stable page_id and increments page_rev.
    """
    pins = load_pins(home=home)
    if not pins:
        return 0
    now = time.time()
    now_int = int(now)
    refreshed = 0
    net_cfg = load_network_config(home=home)

    for pin in pins:
        exp = int(pin.get("expires_at") or 0)
        if exp and exp <= now_int:
            continue
        raw_path = str(pin.get("source_path") or "").strip()
        if not raw_path:
            continue
        path = Path(raw_path)
        try:
            st = path.stat()
        except OSError:
            continue
        prev_mtime_ns = int(pin.get("source_mtime_ns") or 0)
        page_id = str(pin.get("id") or "").strip()
        prev_rev = int(pin.get("page_rev") or 1)
        if prev_mtime_ns <= 0:
            # Backfill mtime without re-uploading pre-existing pins until next real edit
            updated_pin = {**pin, "source_mtime_ns": st.st_mtime_ns}
            if page_id:
                update_pin_if_unchanged(page_id, prev_rev, updated_pin, home=home)
            continue
        if st.st_mtime_ns <= prev_mtime_ns:
            continue
        # Do not loop endlessly on a revision that already failed secret/safety checks
        if st.st_mtime_ns == int(pin.get("last_failed_mtime_ns") or 0):
            continue
        # Wait for edits to settle before re-bundling
        if (now - st.st_mtime) < debounce_s:
            continue

        pin_space = _resolve_space_for_path(raw_path, home=home)
        is_local_only = bool(pin.get("local_only")) or bool(pin_space and pin_space.local_only)

        try:
            bundled = bundle_html_file(
                path,
                title=str(pin.get("title") or "") or None,
                inline_external_fonts=(
                    bool(pin.get("inline_external_fonts", True)) and not is_local_only
                ),
                home=home,
            )
        except (SafeReadError, SecretLeakError, ValueError) as exc:
            log.warning("Skipping auto-refresh for %s (%s): %s", page_id or path.name, path, exc)
            if page_id:
                update_pin_if_unchanged(
                    page_id,
                    prev_rev,
                    {**pin, "last_failed_mtime_ns": st.st_mtime_ns},
                    home=home,
                )
            continue
        except OSError:
            continue

        stays_local = is_local_only or bundled.local_only
        relay_pending = bool(pin.get("relay_pending")) and not stays_local
        if stays_local or (relay_pending and not is_relay_configured(home=home)):
            local_sha = hashlib.sha256(bundled.html.encode("utf-8")).hexdigest()
            resolved_id = page_id or local_sha[:12]
            page_rev = prev_rev + 1
            ttl_s = max(3600, min(90 * 86400, (exp - now_int) if exp > now_int else 30 * 86400))
            local_html_path = write_local_page_html(resolved_id, bundled.html, home=home)
            resolved_space_id = (
                (pin_space.id if pin_space is not None else None)
                or bundled.space_id
                or (str(pin.get("space_id") or "").strip() or None)
            )
            local_record = {
                **pin,
                "id": resolved_id,
                "page_rev": page_rev,
                "title": bundled.title,
                "source_mtime_ns": st.st_mtime_ns,
                "last_failed_mtime_ns": 0,
                "sha256": local_sha,
                "viewer_url": f"#page={resolved_id}",
                "local_html_path": str(local_html_path),
                "plaintext_bytes": bundled.bundled_bytes,
                "ciphertext_bytes": 0,
                "inlined_local_assets": bundled.inlined_local_assets,
                "inlined_external_fonts": 0,
                "inline_external_fonts": False,
                "updated_at": now_int,
                "expires_at": now_int + ttl_s,
            }
            if stays_local:
                local_record["local_only"] = True
                local_record.pop("relay_pending", None)
            if resolved_space_id:
                local_record["space_id"] = resolved_space_id
            local_record.pop("relay_url", None)
            local_record.pop("key_b64url", None)
            if update_pin_if_unchanged(resolved_id, prev_rev, local_record, home=home):
                refreshed += 1
            continue

        identity = load_active_upload_identity(home=home)
        relay_url = str(pin.get("relay_url") or net_cfg.relay_url).rstrip("/")
        source_machine = _normalize_source_machine(pin.get("source_machine"), home=home)
        source_ref = f"{source_machine}://{bundled.source_path.name}"
        ttl_s = max(3600, min(90 * 86400, (exp - now_int) if exp > now_int else 30 * 86400))

        encrypted = encrypt_html_blob(
            bundled.html,
            title=bundled.title,
            source_ref=source_ref,
        )
        try:
            receipt = BlossomClient(relay_url).upload_blob(
                identity, encrypted.ciphertext, ttl_seconds=ttl_s
            )
        except BlossomError:
            continue

        resolved_id = page_id or receipt.sha256[:12]
        page_rev = prev_rev + 1
        updated_record = {
            **pin,
            "id": resolved_id,
            "page_rev": page_rev,
            "title": bundled.title,
            "source_mtime_ns": st.st_mtime_ns,
            "last_failed_mtime_ns": 0,
            "sha256": receipt.sha256,
            "plaintext_bytes": bundled.bundled_bytes,
            "ciphertext_bytes": receipt.size,
            "inlined_local_assets": bundled.inlined_local_assets,
            "inlined_external_fonts": bundled.inlined_external_fonts,
            "updated_at": now_int,
            "expires_at": now_int + ttl_s,
            "key_b64url": encrypted.key_b64url,
        }
        if relay_pending:
            updated_record.update({"relay_url": relay_url, "viewer_url": net_cfg.viewer_url})
            updated_record.pop("relay_pending", None)
            updated_record.pop("local_html_path", None)
        # Guard against pin deletion or concurrent manual save during upload!
        if not update_pin_if_unchanged(resolved_id, prev_rev, updated_record, home=home):
            continue
        queue_envelope_to_peers(
            msg_type="page/card",
            payload={
                "card_id": resolved_id,
                "page_rev": page_rev,
                "title": bundled.title,
                "source_machine": source_machine,
                "source_ref": source_ref,
                "sha256": receipt.sha256,
                "relay_url": relay_url,
                "key_b64url": encrypted.key_b64url,
                "cached": True,
                "expires_at": now_int + ttl_s,
            },
            ttl_s=ttl_s,
            home=home,
        )
        refreshed += 1

    return refreshed


def _unified_pages_list(
    *,
    user_id: str = DEFAULT_USER,
    allow_ipc_fallback: bool = True,
) -> list[dict[str, object]]:
    """Merge local saved pages + peer-synced cards into one unified, key-free cross-machine list."""
    if allow_ipc_fallback and ask_remote._network_dir_denied():
        remote_err_cls: type[BaseException] | None = None
        try:
            import syke.daemon.ipc as daemon_ipc_mod
            from syke.daemon.ipc import (
                DaemonIpcProtocolError,
                DaemonIpcUnavailable,
                daemon_page_list,
            )

            cand_remote = getattr(daemon_ipc_mod, "DaemonIpcRemoteError", None)
            if isinstance(cand_remote, type) and issubclass(cand_remote, BaseException):
                remote_err_cls = cand_remote

            ipc_res = daemon_page_list(user_id)
        except Exception as exc:
            if remote_err_cls is not None and isinstance(exc, remote_err_cls):
                raise RuntimeError(str(exc) or "Failed to list pages") from exc
            if isinstance(
                exc, (ImportError, DaemonIpcUnavailable, DaemonIpcProtocolError, OSError)
            ):
                raise RuntimeError(
                    f"Could not reach local Syke daemon to list pages: {exc}"
                ) from exc
            raise

        if isinstance(ipc_res, dict):
            if ipc_res.get("ok") is False:
                raise RuntimeError(str(ipc_res.get("error") or "Failed to list pages"))
            raw_pages = ipc_res.get("pages")
            items = raw_pages if isinstance(raw_pages, list) else []
        elif isinstance(ipc_res, list):
            items = ipc_res
        else:
            items = []

        out_items: list[dict[str, object]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            clean = {k: v for k, v in item.items() if k not in _SECRET_RESPONSE_KEYS}
            pid = str(clean.get("id") or "")
            if pid and "local_url" not in clean:
                local_url = _local_page_url(pid)
                if local_url:
                    clean["local_url"] = local_url
            out_items.append(clean)
        return out_items

    now = int(time.time())
    net_cfg = load_network_config()
    by_id: dict[str, dict[str, object]] = {}

    for p in load_pins():
        sha = str(p.get("sha256") or "").lower().strip()
        exp = int(p.get("expires_at") or 0)
        if exp and exp <= now:
            continue
        pid = str(p.get("id") or sha[:12])
        src_path = str(p.get("source_path") or "")
        pin_space = _resolve_space_for_path(src_path) if src_path else None
        is_local_only = bool(p.get("local_only")) or bool(pin_space and pin_space.local_only)
        relay_pending = bool(p.get("relay_pending")) and not is_local_only
        local_url = _local_page_url(pid)
        if is_local_only or relay_pending:
            page_url_val = local_url or f"#page={pid}"
            relay_val = ""
        else:
            viewer = str(p.get("viewer_url") or net_cfg.viewer_url).rstrip("/")
            page_url_val = f"{viewer}/#page={pid}"
            relay_val = str(p.get("relay_url") or net_cfg.relay_url)
        entry: dict[str, object] = {
            "id": pid,
            "page_rev": int(p.get("page_rev") or 1),
            "title": str(p.get("title") or "Untitled"),
            "origin": "local",
            "source_machine": _normalize_source_machine(p.get("source_machine")),
            "source_path": src_path,
            "sha256": sha,
            "relay_url": relay_val,
            "page_url": page_url_val,
            "ciphertext_bytes": int(p.get("ciphertext_bytes") or 0),
            "expires_at": exp,
            "updated_at": int(p.get("updated_at") or p.get("created_at") or 0),
        }
        if is_local_only:
            entry["local_only"] = True
            if p.get("local_html_path"):
                entry["local_html_path"] = str(p["local_html_path"])
        if relay_pending:
            entry["relay_pending"] = True
        resolved_sp_id = str(p.get("space_id") or "").strip() or (
            pin_space.id if pin_space is not None else ""
        )
        if resolved_sp_id:
            entry["space_id"] = resolved_sp_id
        if local_url:
            entry["local_url"] = local_url
        by_id[pid] = entry

    for c in NetOutboxDB().list_cards(include_keys=False):
        sha = str(c.get("sha256") or "").lower().strip()
        cid = str(c.get("card_id") or sha[:12])
        existing = by_id.get(cid)
        if existing is not None:
            if existing.get("local_only"):
                continue
            # Prefer higher page_rev if peer card is newer than local snapshot
            if int(c.get("page_rev") or 0) <= int(existing.get("page_rev") or 0):
                continue
        local_url = _local_page_url(cid)
        synced_entry: dict[str, object] = {
            "id": cid,
            "page_rev": int(c.get("page_rev") or 1),
            "title": str(c.get("title") or "Untitled"),
            "origin": "synced",
            "source_machine": str(c.get("source_machine") or "peer"),
            "source_ref": str(c.get("source_ref") or ""),
            "sha256": sha,
            "relay_url": str(c.get("relay_url") or net_cfg.relay_url),
            "page_url": f"{net_cfg.viewer_url.rstrip('/')}/#page={cid}",
            "cached": bool(c.get("cached", True)),
            "expires_at": int(c.get("expires_at") or 0),
            "updated_at": int(c.get("updated_at") or 0),
        }
        if local_url:
            synced_entry["local_url"] = local_url
        by_id[cid] = synced_entry

    return sorted(by_id.values(), key=lambda x: int(x.get("updated_at") or 0), reverse=True)


def _execute_page_remove(
    page_id: str,
    *,
    delete_remote: bool,
    use_json: bool = False,
    user_id: str = DEFAULT_USER,
    allow_ipc_fallback: bool = True,
) -> None:
    if allow_ipc_fallback and ask_remote._network_dir_denied():
        remote_err_cls: type[BaseException] | None = None
        try:
            import syke.daemon.ipc as daemon_ipc_mod
            from syke.daemon.ipc import (
                DaemonIpcProtocolError,
                DaemonIpcUnavailable,
                daemon_page_remove,
            )

            cand_remote = getattr(daemon_ipc_mod, "DaemonIpcRemoteError", None)
            if isinstance(cand_remote, type) and issubclass(cand_remote, BaseException):
                remote_err_cls = cand_remote

            ipc_res = daemon_page_remove(
                user_id,
                page_id=page_id,
                delete_remote=delete_remote,
            )
        except Exception as exc:
            if remote_err_cls is not None and isinstance(exc, remote_err_cls):
                err_msg = str(exc) or f"Page remove failed for {page_id!r}"
                if use_json:
                    click.echo(json.dumps({"ok": False, "error": err_msg}))
                else:
                    console.print(f"[red]Error:[/red] {err_msg}")
                raise SystemExit(1) from exc
            if isinstance(
                exc, (ImportError, DaemonIpcUnavailable, DaemonIpcProtocolError, OSError)
            ):
                err_msg = f"Could not reach local Syke daemon to remove page: {exc}"
                if use_json:
                    click.echo(json.dumps({"ok": False, "error": err_msg}))
                else:
                    console.print(f"[red]Error:[/red] {err_msg}")
                raise SystemExit(1) from exc
            raise

        if not isinstance(ipc_res, dict) or ipc_res.get("ok") is False:
            err_msg = str(
                (ipc_res.get("error") if isinstance(ipc_res, dict) else None)
                or f"No saved page matching {page_id!r}"
            )
            if use_json:
                click.echo(json.dumps({"ok": False, "error": err_msg}))
            else:
                console.print(f"[yellow]{err_msg}[/yellow]")
            raise SystemExit(1)

        out_res = {"ok": True, **ipc_res}
        if use_json:
            click.echo(json.dumps(out_res, indent=2))
            return
        pid = str(out_res.get("id") or page_id)
        title = str(out_res.get("title") or pid)
        suffix = " (deleted encrypted blob on relay)" if out_res.get("remote_deleted") else ""
        console.print(f"[green]✓[/green] Removed {title} ({pid}){suffix}")
        if out_res.get("remote_warning"):
            console.print(
                f"  [yellow]note:[/yellow] relay blob delete skipped: {out_res['remote_warning']}"
            )
        return

    outbox = NetOutboxDB()
    synced_match = next(
        (
            c
            for c in outbox.list_cards(include_keys=False)
            if c.get("card_id") == page_id or str(c.get("sha256", "")).startswith(page_id)
        ),
        None,
    )
    removed = remove_pin(page_id)
    deleted_synced = outbox.delete_card(page_id)
    if removed is None and deleted_synced == 0:
        if use_json:
            click.echo(json.dumps({"ok": False, "error": f"No saved page matching {page_id!r}"}))
        else:
            console.print(f"[yellow]No saved page matching {page_id!r}[/yellow]")
        raise SystemExit(1)

    source_meta = removed or synced_match or {}
    is_local_only = bool(removed and _stays_on_this_machine(removed))
    sha = str(source_meta.get("sha256") or "")
    pid = str(source_meta.get("id") or source_meta.get("card_id") or page_id)
    title = str(source_meta.get("title") or page_id)

    remote_deleted = False
    remote_warning: str | None = None
    if delete_remote and sha and not is_local_only:
        identity = load_active_upload_identity()
        relay_url = str(source_meta.get("relay_url") or load_network_config().relay_url)
        try:
            BlossomClient(relay_url).delete_blob(identity, sha)
            remote_deleted = True
        except BlossomError as exc:
            remote_warning = str(exc)

    queued: list[str] = []
    if not is_local_only:
        queued = queue_envelope_to_peers(
            msg_type="page/delete",
            payload={
                "card_id": pid,
                "sha256": sha,
            },
            ttl_s=7 * 86400,
        )
        if queued:
            from syke.net.relay_ws import run_async

            try:
                run_async(asyncio.wait_for(drain_outbox_only(), timeout=5.0))
            except Exception:
                pass
            poke_daemon_net(user_id)
    if use_json:
        out: dict[str, object] = {
            "ok": True,
            "id": pid,
            "title": title,
            "remote_deleted": remote_deleted,
            "peers_notified": len(queued),
        }
        if remote_warning:
            out["remote_warning"] = remote_warning
        click.echo(json.dumps(out, indent=2))
        return
    suffix = " (deleted encrypted blob on relay)" if remote_deleted else ""
    console.print(f"[green]✓[/green] Removed {title} ({pid}){suffix}")
    if remote_warning:
        console.print(f"  [yellow]note:[/yellow] relay blob delete skipped: {remote_warning}")


def _execute_page_open(
    *,
    port: int | None,
    page_id: str | None,
    open_browser: bool = False,
    standalone: bool = False,
    use_json: bool = False,
) -> None:
    import webbrowser
    from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

    from syke import config as syke_config
    from syke.daemon.web import web_server_status

    local_url = _local_page_url(page_id)
    is_local_only_pin = False
    if page_id and not ask_remote._network_dir_denied():
        try:
            for p in load_pins():
                if (
                    p.get("id") == page_id or str(p.get("sha256", "")).startswith(page_id)
                ) and _stays_on_this_machine(p):
                    is_local_only_pin = True
                    break
        except OSError:
            pass
    try:
        viewer_base = load_network_config().viewer_url.rstrip("/")
    except Exception:
        viewer_base = "https://view.mysyke.com"
    if is_local_only_pin:
        page_url = local_url or f"#page={page_id}"
    else:
        page_url = f"{viewer_base}/#page={page_id}" if page_id else f"{viewer_base}/"

    # Prefer the daemon's key-free local web viewer when reachable and neither --standalone
    # nor a custom --port was requested (non-blocking, zero terminal hang, zero raw key).
    if not standalone and port is None and syke_config.WEB_ENABLED and local_url:
        daemon_web = web_server_status(syke_config.WEB_PORT)
        if daemon_web.get("reachable"):
            if use_json:
                click.echo(
                    json.dumps(
                        {
                            "ok": True,
                            "mode": "daemon",
                            "page_id": page_id,
                            "local_url": local_url,
                            "page_url": page_url,
                        },
                        indent=2,
                    )
                )
            else:
                console.print(f"[green]✓[/green] Open here:        {local_url}")
                console.print(f"  Open any device:  {page_url}")
            if open_browser:
                webbrowser.open(local_url)
            return

    # Security wall: never launch a foreground raw-key server or print `#k=<KEY>` inside
    # AI agent harnesses or non-interactive sandboxes.
    if _is_agent_env() or ask_remote._network_dir_denied():
        human_cmd = (
            f"syke page open {page_id} --standalone" if page_id else "syke page open --standalone"
        )
        if use_json:
            env = build_error_envelope(
                code="HUMAN_APPROVAL_REQUIRED",
                message=(
                    "Standalone `syke page open` launches a foreground raw-key viewer and is "
                    f"human-only. Use the key-free local daemon URL or `{viewer_base}/#page=<id>`."
                ),
                command=f"syke page open {page_id}".strip(),
                do_not_do=(
                    "Agents must never launch the foreground raw-key viewer "
                    "or expose page decryption keys."
                ),
                recovery_hint=(
                    "Start the daemon (`syke setup daemon start`) for key-free local viewing, "
                    f"or ask the human to run `{human_cmd}` in their own terminal."
                ),
                human_command=human_cmd,
            )
            env["data"] = {"local_url": local_url, "page_url": page_url}
            click.echo(json.dumps(env, indent=2))
        else:
            console.print(
                "[red]Blocked:[/red] Standalone raw-key viewer is human-only and cannot run "
                "inside an AI agent or non-interactive environment."
            )
            if local_url:
                console.print(f"  Open here (when daemon running): {local_url}")
            console.print(f"  Open any device:                 {page_url}")
            console.print(f"  [dim]Human fallback: {human_cmd}[/dim]")
        raise SystemExit(EXIT_HUMAN_REQUIRED)

    standalone_port = 8798 if port is None else port
    pkg_viewer_dir = Path(__file__).resolve().parents[1] / "viewer_assets"
    repo_viewer_dir = Path(__file__).resolve().parents[2] / "viewer"
    viewer_dir = pkg_viewer_dir if (pkg_viewer_dir / "index.html").is_file() else repo_viewer_dir
    if not viewer_dir.is_dir():
        console.print(
            f"[red]Viewer assets missing (checked {pkg_viewer_dir} and {repo_viewer_dir})[/red]"
        )
        raise SystemExit(1)

    sandbox_csp = (
        "default-src 'none'; script-src 'unsafe-inline' 'wasm-unsafe-eval'; "
        "style-src 'unsafe-inline'; img-src data: blob:; font-src data:; "
        "media-src data: blob:; connect-src 'none'; form-action 'none'; base-uri 'none';"
    )

    class _LocalViewerHandler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(viewer_dir), **kwargs)

        def end_headers(self) -> None:
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            if self.path.split("?", 1)[0].endswith("/sandbox/frame.html"):
                self.send_header("Content-Security-Policy", sandbox_csp)
            super().end_headers()

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", standalone_port), _LocalViewerHandler)
    actual_port = server.server_address[1]
    url = f"http://127.0.0.1:{actual_port}/"
    if page_id:
        pins = load_pins()
        match = next(
            (
                p
                for p in pins
                if p.get("id") == page_id or str(p.get("sha256", "")).startswith(page_id)
            ),
            None,
        )
        if match is None:
            cards = NetOutboxDB().list_cards(include_keys=True)
            match = next(
                (
                    c
                    for c in cards
                    if c.get("card_id") == page_id or str(c.get("sha256", "")).startswith(page_id)
                ),
                None,
            )
        if match and match.get("key_b64url") and match.get("sha256"):
            r_param = _relay_host_param(
                str(match.get("relay_url") or load_network_config().relay_url)
            )
            url = (
                f"http://127.0.0.1:{actual_port}/"
                f"#b={match['sha256']}&r={r_param}&k={match['key_b64url']}"
            )
    console.print(f"[green]✓[/green] Local zero-trust viewer listening on 127.0.0.1:{actual_port}")
    console.print(f"  Open: {url}")
    console.print("  Press Ctrl+C to stop.")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


@click.group(short_help="Save and view private in-place HTML pages across your devices.")
def page() -> None:
    """Save, list, open, and remove private encrypted HTML pages (files stay in place)."""


@page.command("save")
@click.argument("file_path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--title", default=None, help="Display title (defaults to HTML <title>)")
@click.option("--ttl", default="30d", show_default=True, help="Encrypted retention (e.g. 7d, 30d)")
@click.option("--relay", "relay_override", default=None, help="Override relay URL for this page")
@click.option("--no-fonts", is_flag=True, help="Skip inlining external Google Fonts")
@click.option(
    "--direct-key",
    is_flag=True,
    help="[HUMAN-ONLY] Also print a direct unlock link for unlinked in-app browsers",
)
@click.option("--json", "use_json", is_flag=True, help="Output structured JSON")
@click.pass_context
def page_save(
    ctx: click.Context,
    file_path: Path,
    title: str | None,
    ttl: str,
    relay_override: str | None,
    no_fonts: bool,
    direct_key: bool,
    use_json: bool,
) -> None:
    """Bundle an HTML page in place, encrypt it, and sync across devices (returns #page=<id>)."""
    user_id = (ctx.obj or {}).get("user", DEFAULT_USER)
    _execute_page_save(
        file_path=file_path,
        title=title,
        ttl=ttl,
        relay_override=relay_override,
        no_fonts=no_fonts,
        direct_key=direct_key,
        use_json=use_json,
        user_id=user_id,
    )


@page.command("list")
@click.option("--json", "use_json", is_flag=True, help="Output unified page list as JSON (no keys)")
@click.pass_context
def page_list(ctx: click.Context, use_json: bool) -> None:
    """List all saved pages across your machines (local + synced, keys omitted)."""
    user_id = (ctx.obj or {}).get("user", DEFAULT_USER)
    try:
        pages = _unified_pages_list(user_id=user_id)
    except RuntimeError as exc:
        if use_json:
            click.echo(json.dumps({"ok": False, "error": str(exc)}))
        else:
            console.print(f"[red]Error:[/red] {exc}")
        raise SystemExit(1) from exc
    if use_json:
        click.echo(json.dumps(pages, indent=2))
        return
    if not pages:
        console.print("[dim]No saved pages yet. Save one with: syke page save ./index.html[/dim]")
        return
    for p in pages:
        origin = p.get("origin", "local")
        machine = p.get("source_machine", "device")
        console.print(
            f"  [bold]{p.get('id')}[/bold]  {p.get('title')}  "
            f"[dim]({machine} · {origin})  {p.get('page_url')}[/dim]"
        )


@page.command("remove")
@click.argument("page_id")
@click.option(
    "--keep-remote",
    is_flag=True,
    help="Keep the encrypted blob on your relay (only remove locally and from peers)",
)
@click.option("--json", "use_json", is_flag=True, help="Output structured JSON")
@click.pass_context
def page_remove(ctx: click.Context, page_id: str, keep_remote: bool, use_json: bool) -> None:
    """Remove a saved page across your devices (deletes encrypted relay blob by default)."""
    user_id = (ctx.obj or {}).get("user", DEFAULT_USER)
    _execute_page_remove(
        page_id,
        delete_remote=(not keep_remote),
        use_json=use_json,
        user_id=user_id,
    )


@page.command("open")
@click.argument("page_id", required=False)
@click.option(
    "--port",
    default=None,
    type=int,
    help="Localhost port for standalone fallback server (default: 8798)",
)
@click.option(
    "--standalone",
    is_flag=True,
    help="[HUMAN-ONLY] Run an ephemeral standalone viewer server instead of using the daemon",
)
@click.option("--open", "open_browser", is_flag=True, help="Launch your browser automatically")
@click.option("--json", "use_json", is_flag=True, help="Output structured JSON")
def page_open(
    page_id: str | None,
    port: int | None,
    standalone: bool,
    open_browser: bool,
    use_json: bool,
) -> None:
    """Open/print key-free local viewer URL (daemon 127.0.0.1:8765; human-only --standalone)."""
    _execute_page_open(
        port=port,
        page_id=page_id,
        open_browser=open_browser,
        standalone=standalone,
        use_json=use_json,
    )
