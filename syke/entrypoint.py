"""Public CLI entrypoint for Syke — <50ms lazy-loaded 8-verb agent & human interface."""

from __future__ import annotations

import getpass
import json
import os
import sys
import tomllib
from collections.abc import Iterator, MutableMapping
from importlib import import_module
from pathlib import Path

import click

from syke import __version__


def _ensure_accessible_cwd() -> None:
    """Fall back to Path.home() if os.getcwd() fails (e.g. macOS TCC-restricted CWD)."""
    try:
        os.getcwd()
    except OSError:
        try:
            os.chdir(Path.home())
        except OSError:
            pass


_ensure_accessible_cwd()

# The 8 clean top-level verbs shown in `syke --help` and `syke --schema`.
# Format: name -> (module_path, attr_name, short_help)
_PRIMARY_REGISTRY: dict[str, tuple[str, str, str]] = {
    "memex": (
        "syke.cli_commands.status",
        "memex",
        "Read local MEMEX.md, refresh synthesis, open timeline, or view trends.",
    ),
    "ask": (
        "syke.cli_commands.ask",
        "ask",
        "Full-quality recall locally or on any paired peer (--on <peer|auto>).",
    ),
    "record": (
        "syke.cli_commands.record",
        "record",
        "Remember a durable note locally (add --share to notify peers now).",
    ),
    "page": (
        "syke.cli_commands.page",
        "page",
        "Save, list, open, or remove private HTML pages across your devices.",
    ),
    "peers": (
        "syke.cli_commands.pair",
        "peers",
        "List, inspect, ping, pair, revoke peers, read peer notes, or sync.",
    ),
    "share": (
        "syke.cli_commands.share",
        "share",
        "Share an HTML page privately or publicly (human-gated; audit/revoke).",
    ),
    "trust": (
        "syke.cli_commands.trust",
        "trust",
        "Security boundary audit, health doctor (--fix), status, cost, search, panic.",
    ),
    "setup": (
        "syke.cli_commands.setup",
        "setup",
        (
            "Onboarding (--agent), auth, pi (status/upgrade), daemon, web, spaces, "
            "config, relay (self-host), harnesses, update."
        ),
    ),
}

# Hidden backward-compatible aliases (LaunchAgents, existing hooks, scripts, and tests).
_HIDDEN_COMPAT_REGISTRY: dict[str, tuple[str, str]] = {
    "daemon": ("syke.cli_commands.daemon", "daemon"),
    "status": ("syke.cli_commands.status", "status"),
    "doctor": ("syke.cli_commands.status", "doctor"),
    "auth": ("syke.cli_commands.auth", "auth"),
    "config": ("syke.cli_commands.config", "config"),
    "web": ("syke.cli_commands.web", "web"),
    "cost": ("syke.cli_commands.maintenance", "cost"),
    "observe": ("syke.cli_commands.status", "observe"),
    "sync": ("syke.cli_commands.maintenance", "sync"),
    "connect": ("syke.cli_commands.status", "connect"),
    "self-update": ("syke.cli_commands.daemon", "self_update"),
    "install-current": ("syke.cli_commands.maintenance", "install_current"),
    "_macos-filesystem-probe": ("syke.cli_commands.internal", "macos_filesystem_probe"),
    "macos-filesystem-probe": ("syke.cli_commands.internal", "macos_filesystem_probe"),
}

PRIMARY_COMMANDS: tuple[str, ...] = tuple(_PRIMARY_REGISTRY.keys())
ADVANCED_COMMANDS: tuple[str, ...] = ()


def _fast_default_user() -> str:
    """Resolve DEFAULT_USER in <1ms using only stdlib (env > config.toml > OS username)."""
    env_user = os.getenv("SYKE_USER", "").strip()
    if env_user:
        return env_user
    cfg_path = Path.home() / ".syke" / "config.toml"
    if cfg_path.is_file():
        try:
            raw = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
            top_user = raw.get("user")
            if isinstance(top_user, str) and top_user.strip():
                return top_user.strip()
            general = raw.get("general")
            if isinstance(general, dict):
                gen_user = general.get("user")
                if isinstance(gen_user, str) and gen_user.strip():
                    return gen_user.strip()
        except (OSError, tomllib.TOMLDecodeError):
            pass
    try:
        return getpass.getuser() or "default"
    except Exception:
        return "default"


class _LazyCommandDict(MutableMapping[str, click.Command]):
    """Dict-like mapping so `cli.commands['share']` works lazily without eager imports."""

    def __init__(self, group: LazySykeGroup) -> None:
        self._group = group
        self._cache: dict[str, click.Command] = {}
        self._extra: dict[str, click.Command] = {}

    def _all_names(self) -> list[str]:
        seen: list[str] = list(_PRIMARY_REGISTRY.keys())
        for name in _HIDDEN_COMPAT_REGISTRY:
            if name not in seen:
                seen.append(name)
        for name in self._extra:
            if name not in seen:
                seen.append(name)
        return seen

    def __getitem__(self, key: str) -> click.Command:
        if key in self._extra:
            return self._extra[key]
        if key in self._cache:
            return self._cache[key]
        cmd = self._group._load_registered_command(key)
        if cmd is None:
            raise KeyError(key)
        self._cache[key] = cmd
        return cmd

    def __setitem__(self, key: str, value: click.Command) -> None:
        self._extra[key] = value
        self._cache[key] = value

    def __delitem__(self, key: str) -> None:
        self._extra.pop(key, None)
        self._cache.pop(key, None)

    def __iter__(self) -> Iterator[str]:
        return iter(self._all_names())

    def __len__(self) -> int:
        return len(self._all_names())

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, str):
            return False
        return (
            key in self._extra
            or key in self._cache
            or key in _PRIMARY_REGISTRY
            or key in _HIDDEN_COMPAT_REGISTRY
        )


def _extract_schema_command_path(root: click.Group, args: list[str]) -> list[str]:
    """Walk Click tree for tokens around `--schema` (`syke --schema ask` or `syke ask --schema`)."""
    path: list[str] = []
    ctx = click.Context(root, info_name="syke")
    current: click.Command = root
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            break
        if tok == "--schema":
            i += 1
            continue
        if tok in {"--user", "-u", "--provider", "-p", "--search"}:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        if isinstance(current, click.Group):
            nxt = current.get_command(ctx, tok)
            if nxt is not None:
                path.append(tok)
                current = nxt
                ctx = click.Context(current, parent=ctx, info_name=tok)
                i += 1
                continue
        path.append(tok)
        break
    return path


class LazySykeGroup(click.Group):
    """Lazy-loading top-level CLI group keeping discovery & `--help` under ~40ms."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.commands = _LazyCommandDict(self)  # type: ignore[assignment]

    @property
    def primary_help_map(self) -> dict[str, str]:
        return {name: spec[2] for name, spec in _PRIMARY_REGISTRY.items()}

    def main(self, *args, **kwargs):
        _ensure_accessible_cwd()
        return super().main(*args, **kwargs)

    def _load_registered_command(self, name: str) -> click.Command | None:
        _ensure_accessible_cwd()
        spec = _PRIMARY_REGISTRY.get(name)
        if spec is not None:
            mod = import_module(spec[0])
            cmd = getattr(mod, spec[1])
            return cmd
        hidden_spec = _HIDDEN_COMPAT_REGISTRY.get(name)
        if hidden_spec is not None:
            mod = import_module(hidden_spec[0])
            cmd = getattr(mod, hidden_spec[1])
            return cmd
        return None

    def list_commands(self, ctx: click.Context) -> list[str]:
        return list(PRIMARY_COMMANDS)

    def get_command(self, ctx: click.Context, cmd_name: str) -> click.Command | None:
        try:
            return self.commands[cmd_name]
        except KeyError:
            return None

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        # Intercept global `--schema` at root OR on any nested subcommand path
        head = args[: args.index("--")] if "--" in args else args
        if "--schema" in head:
            ctx.ensure_object(dict)
            ctx.obj["_schema_path"] = _extract_schema_command_path(self, head)
            # Keep only root options (--user/-u) so Click invokes the root callback cleanly
            filtered: list[str] = ["--schema"]
            i = 0
            while i < len(head):
                if head[i] in {"--user", "-u"} and i + 1 < len(head):
                    filtered.extend([head[i], head[i + 1]])
                    i += 2
                    continue
                i += 1
            return super().parse_args(ctx, filtered)
        return super().parse_args(ctx, args)

    def format_commands(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        # Render directly from static registry so `syke --help` avoids all heavy imports (<35ms)
        rows = [(name, spec[2]) for name, spec in _PRIMARY_REGISTRY.items()]
        with formatter.section("Commands"):
            formatter.write_dl(rows)


@click.group(
    cls=LazySykeGroup,
    invoke_without_command=True,
    epilog=(
        "\b\n"
        "Agent Discovery (<50ms offline):\n"
        "  syke --json                    Full orientation (peers, pages, health, next actions)\n"
        '  syke --search "ask peer"       Find commands and flags by intent\n'
        "  syke ask --schema              Live JSON schema with dynamic peer names\n\n"
        "\b\n"
        "Everyday Examples:\n"
        "  syke memex                     Read your living memory map\n"
        '  syke ask "What changed?"       Ask local Syke (or add --on <peer>)\n'
        "  syke page save report.html     Save an HTML page for your paired devices\n"
    ),
)
@click.option(
    "--user",
    "-u",
    default=_fast_default_user,
    help="Person ID for this installation (one shared store)",
)
@click.option("--verbose", "-v", is_flag=True, help="Verbose logging")
@click.option("--provider", "-p", default=None, help="Override LLM provider for this invocation")
@click.option(
    "--json",
    "root_json",
    is_flag=True,
    help="Output instant <50ms Agent Orientation Card (or JSON for --search)",
)
@click.option(
    "--schema",
    "schema_flag",
    is_flag=True,
    help="Print live JSON Schema for root or any subcommand (e.g. `syke ask --schema`)",
)
@click.option(
    "--search",
    "search_query",
    default=None,
    help='Find Syke commands by intent offline (e.g. `syke --search "ask peer"`)',
)
@click.version_option(__version__)
@click.pass_context
def cli(
    ctx: click.Context,
    user: str,
    verbose: bool,
    provider: str | None,
    root_json: bool,
    schema_flag: bool,
    search_query: str | None,
) -> None:
    """Syke — Local-first personal memory sidekick & E2EE peer mesh."""
    _ensure_accessible_cwd()
    ctx.ensure_object(dict)
    ctx.obj["user"] = user
    ctx.obj["provider"] = provider
    ctx.obj["verbose"] = verbose

    if provider:
        os.environ["SYKE_PROVIDER"] = provider

    # Fast <50ms offline paths — NEVER touch logging, DB, Nostr, or Rich!
    if schema_flag:
        from syke.cli_support.discovery import build_command_schema

        schema_path = ctx.obj.get("_schema_path", [])
        payload = build_command_schema(cli, schema_path, user_id=user)
        click.echo(json.dumps(payload, indent=2))
        if not payload.get("ok"):
            ctx.exit(2)
        return

    if search_query is not None:
        from syke.cli_support.discovery import search_capabilities

        result = search_capabilities(search_query, user_id=user)
        if root_json:
            click.echo(json.dumps(result, indent=2))
            return
        matches = result.get("matches") or []
        if not matches:
            click.echo(f"No commands matched {search_query!r}. Run `syke --json` or `syke --help`.")
            return
        click.echo(f"Syke commands matching {search_query!r}:")
        for item in matches:
            tag = f" [{item['safety']}]" if item["safety"] != "auto_allowed" else ""
            display_cmd = item.get("example") or item["command"]
            click.echo(f"  {display_cmd}{tag}")
            click.echo(f"    {item['summary']}")
            if item.get("note"):
                click.echo(f"    Note: {item['note']}")
        return

    if ctx.invoked_subcommand is None:
        from syke.cli_support.discovery import (
            build_orientation_payload,
            render_human_orientation,
        )

        payload = build_orientation_payload(user)
        if root_json:
            click.echo(json.dumps(payload, indent=2))
            return
        click.echo(render_human_orientation(payload))
        return

    # Only initialize logging when actually executing a subcommand
    from syke.metrics import setup_logging

    setup_logging(
        user,
        verbose=verbose,
        file_logging=ctx.invoked_subcommand != "setup",
    )


# Back-compat export for any callers importing SykeGroup
SykeGroup = LazySykeGroup


if __name__ == "__main__":
    sys.exit(cli())
