"""CLI command for explicit private friend links and human-gated public web snapshots."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

import click
from rich.console import Console

from syke.cli_commands.page import _clean_device_name, parse_ttl_seconds
from syke.net.blossom import BlossomClient, BlossomError
from syke.net.crypto import encrypt_html_blob
from syke.net.devices import has_coadmin_authority, load_devices_state
from syke.net.keys import (
    load_active_upload_identity,
    load_network_config,
    load_or_create_owner_identity,
    load_owner_identity_if_present,
)
from syke.pages.bundle import bundle_html_file
from syke.pages.safe_reader import SafeReadError, SecretLeakError
from syke.pages.store import (
    append_share_audit,
    network_dir,
    pop_pending_public_share,
    stage_public_share,
)

console = Console()

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,63}$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_AGENT_ENV_MARKERS = (
    "CLAUDECODE",
    "ANTIGRAVITY_LS_ADDRESS",
    "ANTIGRAVITY_CLI_ALIAS",
    "CODEX_SANDBOX",
    "CODEX_CI",
    "PI_AGENT_SESSION",
    "SYKE_AGENT_ENV",
)
MAX_PUBLIC_BYTES = 10 * 1024 * 1024  # 10 MiB


def _is_agent_environment() -> bool:
    """Detect whether execution is running inside an AI agent harness (even with a PTY)."""
    if any(os.environ.get(var) for var in _AGENT_ENV_MARKERS):
        return True
    return not sys.stdin.isatty()


def _relay_param(relay_url: str) -> str:
    parsed = urlsplit(relay_url)
    if parsed.scheme == "http":
        return quote(relay_url.rstrip("/"), safe="")
    return parsed.netloc or relay_url


def _load_share_audit_entries() -> list[dict[str, object]]:
    path = network_dir() / "shares.jsonl"
    if not path.is_file():
        return []
    entries: list[dict[str, object]] = []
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
                # Belt-and-suspenders scrub so audit never returns any secret material
                safe = {
                    k: v
                    for k, v in raw.items()
                    if k not in {"key", "key_b64", "key_b64url", "secret", "owner_secret_hex"}
                }
                entries.append(safe)
    except OSError:
        return []
    entries.sort(key=lambda item: int(item.get("created_at", 0) or 0), reverse=True)
    return entries


class _ShareGroup(click.Group):
    """Click group that accepts `syke share <file.html> ...` AND `syke share audit|revoke`."""

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        if args and args[0] in self.commands:
            old_params = self.params
            self.params = [p for p in old_params if p.name != "file_path"]
            try:
                res = super().parse_args(ctx, args)
                ctx.params["file_path"] = None
                return res
            finally:
                self.params = old_params
        old_allow = ctx.allow_interspersed_args
        ctx.allow_interspersed_args = True
        try:
            return click.Command.parse_args(self, ctx, args)
        finally:
            ctx.allow_interspersed_args = old_allow


@click.group(
    cls=_ShareGroup,
    invoke_without_command=True,
    short_help="Share an HTML page privately with a friend or (human-gated) publicly.",
)
@click.argument("file_path", required=False, type=click.Path(dir_okay=False, path_type=Path))
@click.option("--title", default=None, help="Display title (defaults to HTML <title>)")
@click.option("--ttl", default="7d", show_default=True, help="Link expiry for private shares")
@click.option("--public", "is_public", is_flag=True, help="Publish UNENCRYPTED static public URL")
@click.option("--slug", default=None, help="Public URL slug (required with --public)")
@click.option(
    "--approve",
    "approve_token",
    default=None,
    help="Human-only approval of a staged --public share token",
)
@click.option("--relay", "relay_override", default=None, help="Override relay URL")
@click.option("--no-fonts", is_flag=True, help="Skip inlining external Google Fonts")
@click.option("--json", "use_json", is_flag=True, help="Output structured JSON")
@click.pass_context
def share(
    ctx: click.Context,
    file_path: Path | None,
    title: str | None,
    ttl: str,
    is_public: bool,
    slug: str | None,
    approve_token: str | None,
    relay_override: str | None,
    no_fonts: bool,
    use_json: bool,
) -> None:
    """Share an in-place HTML page via encrypted friend link or explicit public snapshot.

    Subcommands: `syke share audit`, `syke share revoke <sha_or_slug>`.

    Note: By design there is NO --yes / --force flag for --public shares. When run
    inside an AI agent harness, --public stages a pending approval token that only a
    human in their own terminal can approve.
    """
    if ctx.invoked_subcommand is not None:
        return

    net_cfg = load_network_config()
    relay_url = (relay_override or net_cfg.relay_url).rstrip("/")

    # Handle out-of-band human approval of a staged --public request
    if approve_token:
        if _is_agent_environment():
            console.print(
                "[red]Blocked:[/red] `--approve` must be run by a human in a direct terminal, "
                "not inside an AI agent harness."
            )
            raise SystemExit(1)
        staged = pop_pending_public_share(approve_token.strip())
        if staged is None:
            console.print(f"[red]No valid pending public share for token {approve_token!r}[/red]")
            raise SystemExit(1)
        _execute_human_public_publish(
            source_path=Path(staged["source_path"]),
            slug=str(staged["slug"]),
            title=str(staged["title"]),
            relay_url=str(staged["relay_url"]),
            public_base=net_cfg.public_url,
            no_fonts=no_fonts,
            use_json=use_json,
        )
        return

    if file_path is None:
        raise click.UsageError(
            "Provide a path to an HTML file (or --approve <token>, or `syke share audit|revoke`)."
        )
    if not file_path.exists():
        raise click.BadParameter(f"File not found: {file_path}")

    if is_public:
        clean_slug = (slug or "").strip().lower()
        if not _SLUG_RE.match(clean_slug):
            raise click.BadParameter(
                "--public requires --slug matching ^[a-z0-9][a-z0-9-]{1,63}$ (e.g. syke-plan)"
            )
        try:
            bundled = bundle_html_file(
                file_path,
                title=title,
                max_bytes=MAX_PUBLIC_BYTES,
                inline_external_fonts=not no_fonts,
            )
        except (SafeReadError, SecretLeakError) as exc:
            console.print(f"[red]Blocked:[/red] {exc}")
            raise SystemExit(1) from exc

        # Hard out-of-band human gate when invoked from an agent harness (beats PTY isatty bypass!)
        if _is_agent_environment():
            digest = hashlib.sha256(bundled.html.encode("utf-8")).hexdigest()
            staged = stage_public_share(
                source_path=str(bundled.source_path),
                slug=clean_slug,
                title=bundled.title,
                sha256=digest,
                bundled_bytes=bundled.bundled_bytes,
                relay_url=relay_url,
            )
            msg = {
                "ok": False,
                "status": "approval_required",
                "token": staged["token"],
                "slug": clean_slug,
                "source_path": str(bundled.source_path),
                "bundled_bytes": bundled.bundled_bytes,
                "human_command": f"syke share --approve {staged['token']}",
                "message": (
                    "Refused direct --public publish from agent harness. "
                    "Human must approve in their own terminal."
                ),
            }
            if use_json:
                click.echo(json.dumps(msg, indent=2))
            else:
                console.print("[yellow]Approval required (agent harness detected).[/yellow]")
                kb = bundled.bundled_bytes // 1024
                console.print(f"  File:   {bundled.source_path} ({kb} KB)")
                console.print(f"  Target: {net_cfg.public_url}/{clean_slug}")
                console.print(
                    f"  Run in your own terminal to publish: "
                    f"[bold]syke share --approve {staged['token']}[/bold]"
                )
            raise SystemExit(2)

        _execute_human_public_publish(
            source_path=bundled.source_path,
            slug=clean_slug,
            title=bundled.title,
            relay_url=relay_url,
            public_base=net_cfg.public_url,
            no_fonts=no_fonts,
            use_json=use_json,
        )
        return

    # Tier 2: Private Friend Link (end-to-end encrypted, #k= never sent to server)
    ttl_s = parse_ttl_seconds(ttl, default_days=7)
    try:
        bundled = bundle_html_file(
            file_path,
            title=title,
            inline_external_fonts=not no_fonts,
        )
    except (SafeReadError, SecretLeakError) as exc:
        if use_json:
            click.echo(json.dumps({"ok": False, "error": str(exc)}))
        else:
            console.print(f"[red]Blocked:[/red] {exc}")
        raise SystemExit(1) from exc

    identity = load_active_upload_identity()
    encrypted = encrypt_html_blob(
        bundled.html,
        title=bundled.title,
        source_ref=f"{_clean_device_name()}://{bundled.source_path.name}",
    )

    try:
        receipt = BlossomClient(relay_url).upload_blob(
            identity,
            encrypted.ciphertext,
            ttl_seconds=ttl_s,
        )
    except BlossomError as exc:
        if use_json:
            click.echo(json.dumps({"ok": False, "error": str(exc), "pubkey": identity.pubkey_hex}))
        else:
            console.print(f"[red]Upload failed:[/red] {exc}")
        raise SystemExit(1) from exc

    share_url = (
        f"{net_cfg.viewer_url}/#b={receipt.sha256}"
        f"&r={_relay_param(relay_url)}&k={encrypted.key_b64url}"
    )
    append_share_audit(
        {
            "mode": "private_friend_link",
            "title": bundled.title,
            "source_path": str(bundled.source_path),
            "sha256": receipt.sha256,
            "relay_url": relay_url,
            "ciphertext_bytes": receipt.size,
            "created_at": int(time.time()),
            "expires_at": int(time.time()) + ttl_s,
        }
    )

    if use_json:
        click.echo(
            json.dumps(
                {
                    "ok": True,
                    "mode": "private",
                    "title": bundled.title,
                    "share_url": share_url,
                    "sha256": receipt.sha256,
                    "relay_url": relay_url,
                    "ciphertext_bytes": receipt.size,
                    "expires_in": ttl,
                },
                indent=2,
            )
        )
        return

    console.print(
        f"[green]✓[/green] Created private encrypted friend link for [bold]{bundled.title}[/bold]"
    )
    console.print(f"  Locker:   [dim]{relay_url}[/dim] (ciphertext only · expires in {ttl})")
    console.print(f"  Viewer:   [dim]{net_cfg.viewer_url}[/dim] (open-source static viewer)")
    console.print("  Boundary: Friend sees ONLY this page. Zero access to your machine or syke.db.")
    console.print(f"\n  {share_url}\n")


def _execute_human_public_publish(
    *,
    source_path: Path,
    slug: str,
    title: str,
    relay_url: str,
    public_base: str,
    no_fonts: bool,
    use_json: bool,
) -> None:
    bundled = bundle_html_file(
        source_path,
        title=title,
        max_bytes=MAX_PUBLIC_BYTES,
        inline_external_fonts=not no_fonts,
    )
    console.print("[yellow]⚠ PUBLIC SNAPSHOT WARNING[/yellow]")
    console.print("  Anyone on the internet can read this page unencrypted.")
    console.print("  Your home computer and IP are NOT exposed (served from your relay host).")
    console.print(f"  File:   {bundled.source_path} ({bundled.bundled_bytes // 1024} KB)")
    console.print(f"  URL:    {public_base}/{slug}")

    typed = click.prompt(f"Type '{slug}' to confirm public publish", default="", show_default=False)
    if typed.strip() != slug:
        console.print("[dim]Cancelled — nothing was published.[/dim]")
        raise SystemExit(1)

    dev_state = load_devices_state()
    if dev_state.get("owner_pubkey") and not has_coadmin_authority(dev_state):
        console.print(
            "[red]Blocked:[/red] Public publishing requires co-admin authority (owner.nsec). "
            "Run `syke share --public` from a co-admin machine."
        )
        raise SystemExit(1)

    identity = load_owner_identity_if_present() or load_or_create_owner_identity()
    try:
        BlossomClient(relay_url).publish_public_html(identity, slug, bundled.html)
    except BlossomError as exc:
        console.print(f"[red]Public publish failed:[/red] {exc}")
        raise SystemExit(1) from exc

    public_url = f"{public_base}/{slug}"
    append_share_audit(
        {
            "mode": "public_static",
            "title": bundled.title,
            "source_path": str(bundled.source_path),
            "slug": slug,
            "public_url": public_url,
            "bundled_bytes": bundled.bundled_bytes,
            "created_at": int(time.time()),
        }
    )

    if use_json:
        click.echo(
            json.dumps({"ok": True, "mode": "public", "public_url": public_url, "slug": slug})
        )
        return
    console.print(f"[green]✓[/green] Published static public page: {public_url}")


@share.command("audit")
@click.option("--limit", "-n", default=30, show_default=True, help="Maximum entries to show")
@click.option("--json", "use_json", is_flag=True, help="Output structured JSON")
def share_audit(limit: int, use_json: bool) -> None:
    """List past private friend links and public web snapshots (keys are never stored)."""
    entries = _load_share_audit_entries()[: max(1, limit)]
    if use_json:
        click.echo(json.dumps({"ok": True, "count": len(entries), "entries": entries}, indent=2))
        return
    if not entries:
        console.print("[dim]No shares recorded yet.[/dim]")
        return
    from rich.table import Table

    table = Table(title="Syke Share Audit")
    table.add_column("Mode", style="cyan")
    table.add_column("Title / Target", style="bold")
    table.add_column("Identifier", style="dim")
    for item in entries:
        mode = str(item.get("mode") or "unknown")
        title_txt = str(item.get("title") or item.get("slug") or item.get("source_path") or "")
        ident = str(item.get("slug") or (str(item.get("sha256") or "")[:12]))
        table.add_row(mode, title_txt, ident)
    console.print(table)


@share.command("revoke")
@click.argument("target")
@click.option("--public", "is_public", is_flag=True, help="Delete a public static snapshot by slug")
@click.option("--relay", "relay_override", default=None, help="Override relay URL")
@click.option("--json", "use_json", is_flag=True, help="Output structured JSON")
def share_revoke(
    target: str,
    is_public: bool,
    relay_override: str | None,
    use_json: bool,
) -> None:
    """Delete an uploaded encrypted share blob (by sha256/prefix) or public snapshot (by slug)."""
    net_cfg = load_network_config()
    relay_url = (relay_override or net_cfg.relay_url).rstrip("/")
    clean = target.strip()
    entries = _load_share_audit_entries()

    # Auto-detect whether target refers to a public slug or a sha256 blob
    matched_sha: str | None = None
    matched_slug: str | None = None
    if is_public:
        matched_slug = clean.lower()
    elif _SHA256_RE.match(clean):
        matched_sha = clean.lower()
    else:
        for item in entries:
            sha = str(item.get("sha256") or "").lower()
            slug = str(item.get("slug") or "").lower()
            if sha and sha.startswith(clean.lower()):
                matched_sha = sha
                break
            if slug and slug == clean.lower():
                matched_slug = slug
                is_public = True
                break
        if matched_sha is None and matched_slug is None:
            if _SLUG_RE.match(clean.lower()):
                matched_slug = clean.lower()
                is_public = True
            else:
                msg = f"Could not match {target!r} to a share sha256 or public slug."
                if use_json:
                    click.echo(json.dumps({"ok": False, "error": msg}))
                else:
                    console.print(f"[red]Error:[/red] {msg}")
                raise SystemExit(1)

    if is_public and matched_slug:
        dev_state = load_devices_state()
        if dev_state.get("owner_pubkey") and not has_coadmin_authority(dev_state):
            msg = "Revoking a public page requires co-admin authority (owner.nsec)."
            if use_json:
                click.echo(json.dumps({"ok": False, "error": msg}))
            else:
                console.print(f"[red]Blocked:[/red] {msg}")
            raise SystemExit(1)
        identity = load_owner_identity_if_present() or load_or_create_owner_identity()
        try:
            BlossomClient(relay_url).delete_public_html(identity, matched_slug)
        except BlossomError as exc:
            if use_json:
                click.echo(json.dumps({"ok": False, "error": str(exc)}))
            else:
                console.print(f"[red]Revoke failed:[/red] {exc}")
            raise SystemExit(1) from exc
        append_share_audit(
            {
                "mode": "revoked_public",
                "slug": matched_slug,
                "relay_url": relay_url,
                "created_at": int(time.time()),
            }
        )
        if use_json:
            click.echo(
                json.dumps(
                    {"ok": True, "mode": "public", "revoked": matched_slug, "relay_url": relay_url},
                    indent=2,
                )
            )
            return
        console.print(f"[green]✓[/green] Revoked public page: {net_cfg.public_url}/{matched_slug}")
        return

    assert matched_sha is not None
    identity = load_active_upload_identity()
    try:
        BlossomClient(relay_url).delete_blob(identity, matched_sha)
    except BlossomError as exc:
        if use_json:
            click.echo(json.dumps({"ok": False, "error": str(exc)}))
        else:
            console.print(f"[red]Revoke failed:[/red] {exc}")
        raise SystemExit(1) from exc
    append_share_audit(
        {
            "mode": "revoked_private",
            "sha256": matched_sha,
            "relay_url": relay_url,
            "created_at": int(time.time()),
        }
    )
    if use_json:
        click.echo(
            json.dumps(
                {"ok": True, "mode": "private", "revoked": matched_sha, "relay_url": relay_url},
                indent=2,
            )
        )
        return
    console.print(f"[green]✓[/green] Revoked encrypted share blob: {matched_sha[:12]}…")
