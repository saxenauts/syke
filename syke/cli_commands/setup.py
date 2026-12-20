"""Setup command for the Syke CLI."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import cast

import click
from rich.console import Console

from syke.cli_support.auth_flow import (
    ensure_setup_pi_runtime,
    run_interactive_provider_flow,
)
from syke.cli_support.auth_flow import (
    verify_provider_activation as verify_setup_provider_connection,
)
from syke.cli_support.exit_codes import EXIT_RUNTIME, SykeAuthException
from syke.cli_support.installers import run_managed_checkout_install
from syke.cli_support.providers import provider_payload
from syke.cli_support.render import render_section
from syke.cli_support.setup_support import (
    build_setup_inspect_payload,
    choose_setup_sources_interactive,
    render_setup_inspect_summary,
    run_setup_stage,
    setup_daemon_viability_payload,
)
from syke.config import _is_source_install
from syke.onboarding import write_onboarding_state
from syke.runtime.macos_filesystem_access import (
    macos_filesystem_access_status,
    run_macos_filesystem_access_check,
)
from syke.source_selection import set_selected_sources

console = Console()


def _launch_background_onboarding(
    *,
    user_id: str,
    selected_sources: list[str],
) -> Path:
    from syke.daemon.daemon import LOG_PATH
    from syke.runtime.locator import ensure_syke_launcher, resolve_background_syke_runtime

    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    runtime = resolve_background_syke_runtime()
    launcher = ensure_syke_launcher(runtime)
    cmd = [str(launcher), "--user", user_id, "sync"]
    for source in selected_sources:
        cmd.extend(["--source", source])
    cmd.append("--start-daemon-after")

    with LOG_PATH.open("a", encoding="utf-8") as log_file:
        subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=log_file,
            timeout=60,
            check=True,
            cwd=str(runtime.working_directory) if runtime.working_directory else os.getcwd(),
        )
    return LOG_PATH


def _begin_onboarding(
    *,
    user_id: str,
    selected_sources: list[str],
    total_files: int,
    estimated_minutes: int,
    estimate_method: str,
    persistence: dict[str, object],
) -> tuple[dict[str, object], Path | None, str | None]:
    from syke.daemon.daemon import LOG_PATH

    onboarding = write_onboarding_state(
        user_id,
        selected_sources=selected_sources,
        total_files=total_files,
        estimated_minutes=estimated_minutes,
        estimate_method=estimate_method,
        mode="daemon",
        monitor=str(LOG_PATH),
        persistence=persistence,
    )
    try:
        log_path = _launch_background_onboarding(
            user_id=user_id,
            selected_sources=selected_sources,
        )
    except Exception as exc:
        return onboarding, None, str(exc)
    return onboarding, log_path, None


def _select_agent_sources(
    inspect_info: dict[str, object],
    selected_sources_cli: tuple[str, ...],
) -> tuple[list[str], list[dict[str, object]], list[str]]:
    source_items = cast(list[dict[str, object]], inspect_info.get("sources") or [])
    detected_sources = [cast(str, s["source"]) for s in source_items if s.get("detected")]
    if not selected_sources_cli:
        return detected_sources, source_items, []

    requested = list(dict.fromkeys(selected_sources_cli))
    unknown = [source for source in requested if source not in detected_sources]
    if unknown:
        return [], source_items, unknown
    return requested, source_items, []


def _agent_setup_command(*, selected_sources_cli: tuple[str, ...]) -> str:
    parts = ["syke", "setup", "--agent"]
    for source in selected_sources_cli:
        parts.extend(("--source", source))
    return " ".join(parts)


def _render_macos_filesystem_access(result: dict[str, object]) -> None:
    folders = result.get("folders")
    folder_payload = folders if isinstance(folders, dict) else {}
    for name in ("Desktop", "Documents", "Downloads"):
        raw = folder_payload.get(name)
        item = raw if isinstance(raw, dict) else {}
        status = item.get("status")
        if status == "granted":
            console.print(f"  [green]✓[/green] {name}")
        elif status == "missing":
            console.print(f"  [dim]· {name}: folder does not exist[/dim]")
        else:
            console.print(f"  [yellow]·[/yellow] {name}: not available")
    if not result.get("ok"):
        detail = result.get("detail", "Protected-folder access failed")
        console.print(f"\n  [yellow]{detail}[/yellow]")


def _run_agent_setup(
    user_id: str,
    cli_provider: str | None,
    selected_sources_cli: tuple[str, ...] = (),
) -> dict[str, object]:
    """Non-interactive agent setup. Returns structured JSON result."""
    from syke.cli_support.exit_codes import EXIT_AUTH, SykeRuntimeException

    try:
        inspect_info = build_setup_inspect_payload(user_id=user_id, cli_provider=cli_provider)
    except Exception as exc:
        return {"status": "failed", "error": str(exc), "exit_code": 1}

    selected, _source_items, unknown_sources = _select_agent_sources(
        inspect_info,
        selected_sources_cli,
    )
    if unknown_sources:
        return {
            "status": "failed",
            "error": (
                f"Requested source(s) not detected during setup: {', '.join(unknown_sources)}"
            ),
            "exit_code": 2,
        }

    rerun_command = _agent_setup_command(selected_sources_cli=selected_sources_cli)

    try:
        from syke.llm.pi_client import ensure_pi_binary, get_pi_version

        ensure_pi_binary()
        get_pi_version(install=False)
    except (SykeRuntimeException, OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        return {
            "status": "needs_runtime",
            "error": str(exc),
            "next_steps": [
                "Install Node.js 22.19 or newer",
                rerun_command,
            ],
            "exit_code": EXIT_RUNTIME,
        }
    except Exception as exc:
        return {
            "status": "failed",
            "error": f"Unexpected runtime preparation failure: {exc}",
            "exit_code": 1,
        }

    try:
        inspect_info = build_setup_inspect_payload(user_id=user_id, cli_provider=cli_provider)
    except Exception as exc:
        return {"status": "failed", "error": str(exc), "exit_code": 1}
    selected, source_items, unknown_sources = _select_agent_sources(
        inspect_info,
        selected_sources_cli,
    )
    if unknown_sources:
        return {
            "status": "failed",
            "error": (
                f"Requested source(s) not detected during setup: {', '.join(unknown_sources)}"
            ),
            "exit_code": 2,
        }

    # Check provider
    provider = cast(dict[str, object], inspect_info["provider"])
    if not provider.get("configured"):
        detected = [
            {
                "source": cast(str, s["source"]),
                "files": cast(int, s["files_found"]),
                "format": cast(str, s.get("format_cluster", "")),
            }
            for s in source_items
            if s.get("detected") and cast(str, s["source"]) in selected
        ]
        provider_choices = [
            {
                "id": item.get("id"),
                "label": item.get("label") or item.get("id"),
                "oauth": bool(item.get("oauth")),
                "ready": bool(item.get("ready")),
                "default_model": item.get("default_model"),
            }
            for item in cast(
                list[dict[str, object]],
                inspect_info.get("provider_choices", []),
            )
        ]
        return {
            "status": "needs_provider",
            "user": user_id,
            "detected_sources": detected,
            "provider_choices": provider_choices,
            "instructions": (
                "Choose a provider with the user. Prefer OAuth when available; Pi will "
                "open a browser or show a device code. Never request or print a secret. "
                "After authentication, rerun the setup command."
            ),
            "auth_options": {
                "oauth": "syke setup auth login <provider> --use",
                "api_key": "syke setup auth set <provider> --api-key <KEY> --use",
                "inspect": "syke setup auth status --json",
            },
            "next_steps": [
                "Choose a provider from provider_choices and run the matching auth option",
                rerun_command,
            ],
            "exit_code": EXIT_AUTH,
        }

    provider_id = cast(str, provider.get("id"))
    model_id = cast(str, provider.get("model", ""))

    # Verify provider connection
    try:
        handshake = verify_setup_provider_connection(provider_id, model_id)
    except Exception as exc:
        return {
            "status": "failed",
            "error": f"Provider verification failed: {exc}",
            "next_steps": [
                "syke setup auth status --json",
                rerun_command,
            ],
            "exit_code": EXIT_RUNTIME,
        }

    # Handle managed install (macOS source checkout)
    daemon_info = cast(dict[str, object], inspect_info["daemon"])
    if (
        not daemon_info.get("installable")
        and daemon_info.get("platform") == "Darwin"
        and _is_source_install()
    ):
        try:
            run_managed_checkout_install(
                user_id=user_id, installer="auto", restart_daemon=False, prompt=False
            )
            daemon_info = setup_daemon_viability_payload()
        except (click.ClickException, OSError, RuntimeError) as exc:
            daemon_info = {
                **daemon_info,
                "detail": f"Managed background install failed: {exc}",
            }

    if not daemon_info.get("installable"):
        detail = daemon_info.get("detail") or "no supported background service is available"
        return {
            "status": "failed",
            "error": f"Background service is required for setup: {detail}",
            "next_steps": ["syke trust doctor", rerun_command],
            "exit_code": 1,
        }

    filesystem_access = macos_filesystem_access_status()
    if daemon_info.get("platform") == "Darwin":
        filesystem_access = run_macos_filesystem_access_check(user_id)

    if selected:
        set_selected_sources(user_id, selected)

    total_files = sum(
        cast(int, s.get("files_found", 0))
        for s in source_items
        if s.get("detected") and cast(str, s["source"]) in selected
    )

    estimate_method = "max(2, total_files // 1500 + 3)"
    est = max(2, total_files // 1500 + 3)
    onboarding, log_path, launch_error = _begin_onboarding(
        user_id=user_id,
        selected_sources=selected,
        total_files=total_files,
        estimated_minutes=est,
        estimate_method=estimate_method,
        persistence=cast(dict[str, object], daemon_info.get("persistence") or {}),
    )
    if launch_error:
        return {
            "status": "failed",
            "error": f"Background launch failed: {launch_error}",
            "onboarding": onboarding,
            "next_steps": ["syke trust doctor", rerun_command],
            "exit_code": 1,
        }
    harnesses_installed: list[str] = []
    harnesses_ok = True
    try:
        import logging

        from syke.distribution.context_files import _get_skill_content, install_skill
        from syke.distribution.hooks import install_harness_integrations
        from syke.observe.bootstrap import ensure_adapters
        from syke.runtime.workspace import WORKSPACE_ROOT

        quiet_loggers = [
            logging.getLogger("syke.observe"),
            logging.getLogger("syke.distribution"),
        ]
        prev_levels = [lg.level for lg in quiet_loggers]
        for lg in quiet_loggers:
            lg.setLevel(logging.WARNING)
        try:
            WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)
            for res in ensure_adapters(WORKSPACE_ROOT):
                if res.status == "installed":
                    harnesses_installed.append(f"adapter:{res.source}")
            skill_content = _get_skill_content()
            harnesses_installed.extend(str(p) for p in install_skill())
            harnesses_installed.extend(str(p) for p in install_harness_integrations(skill_content))
        finally:
            for lg, prev in zip(quiet_loggers, prev_levels, strict=True):
                lg.setLevel(prev)
    except Exception:
        harnesses_ok = False

    instructions = (
        "Setup is complete. Background ingestion and synthesis are running now. "
        f"This takes about {est} minutes based on {total_files} detected files. "
        "The user can start using syke ask and add records with syke record immediately — "
        "ordinary synthesis considers those records as it updates memory. "
        "Do NOT run syke setup again. "
        "Check progress with: syke trust status --json"
    )
    next_steps = [
        'syke ask "what am I working on?"',
        "syke --json",
        "syke peers join <invite>",
        "syke peers pair",
        "syke trust status --json",
    ]
    if filesystem_access.get("applicable") and not filesystem_access.get("ok"):
        instructions += f" Protected-folder access is incomplete: {filesystem_access['detail']}."
        next_steps.insert(0, "syke trust doctor")
    return {
        "status": "complete",
        "user": user_id,
        "provider": {"id": provider_id, "model": model_id},
        "handshake": handshake,
        "sources_ingesting": selected,
        "total_files": total_files,
        "estimated_minutes": est,
        "estimate_method": estimate_method,
        "daemon": "started",
        "daemon_persistence": daemon_info.get("persistence"),
        "daemon_detail": daemon_info.get("detail"),
        "filesystem_access": filesystem_access,
        "harnesses": {
            "ok": harnesses_ok,
            "installed_count": len(harnesses_installed),
            "installed": harnesses_installed,
        },
        "monitor": str(log_path) if log_path else None,
        "onboarding": onboarding,
        "instructions": instructions,
        "next_steps": next_steps,
        "exit_code": 0,
    }


@click.group(
    invoke_without_command=True,
    short_help=(
        "Onboarding (--agent), provider auth, daemon, web, spaces, unified config, "
        "relay, harnesses, update."
    ),
    help=(
        "Inspect current setup state, then apply the approved local memory plan.\n\n"
        "Agents: use --agent for structured setup and follow its status and next_steps. "
        "Use --json to inspect without writing. A running background service is required "
        "for setup to complete."
    ),
)
@click.option(
    "--yes",
    "-y",
    is_flag=True,
    help=(
        "Auto-consent non-auth confirmations; requires an already configured "
        "provider unless --provider is set"
    ),
)
@click.option(
    "--json", "use_json", is_flag=True, help="Inspect setup state as JSON without side effects"
)
@click.option(
    "--all-models",
    "all_models",
    is_flag=True,
    help="Include full model lists for all providers in --json output",
)
@click.option(
    "--agent",
    "agent_mode",
    is_flag=True,
    help="Non-interactive agent mode. Returns JSON, acts on current state.",
)
@click.option(
    "--source",
    "selected_sources_cli",
    multiple=True,
    help="Only connect selected detected source(s). Repeatable.",
)
@click.pass_context
def setup(
    ctx: click.Context,
    yes: bool,
    use_json: bool,
    all_models: bool,
    agent_mode: bool,
    selected_sources_cli: tuple[str, ...],
) -> None:
    """Inspect current setup state, then apply the approved local memory plan."""
    if ctx.invoked_subcommand is not None:
        return

    from syke.llm.env import resolve_provider

    user_id = ctx.obj["user"]
    if agent_mode:
        result = _run_agent_setup(
            user_id,
            ctx.obj.get("provider"),
            selected_sources_cli,
        )
        click.echo(json.dumps(result, indent=2))
        ctx.exit(result.get("exit_code", 0))
        return

    if use_json:
        inspect_kwargs: dict[str, object] = {
            "user_id": user_id,
            "cli_provider": ctx.obj.get("provider"),
        }
        if all_models:
            inspect_kwargs["all_models"] = True
        click.echo(
            json.dumps(
                build_setup_inspect_payload(**inspect_kwargs),  # type: ignore[arg-type]
                indent=2,
            )
        )
        return

    console.print(f"\n[bold]syke setup[/bold]  [dim]{user_id}[/dim]")

    cli_provider = ctx.obj.get("provider")
    inspect_info = run_setup_stage(
        "Preparing setup plan...",
        lambda: build_setup_inspect_payload(
            user_id=user_id,
            cli_provider=cli_provider,
        ),
    )
    render_setup_inspect_summary(inspect_info)
    if not yes and not click.confirm("\nApply this setup plan?"):
        console.print("\n  [dim]No changes made.[/dim]")
        return

    detected_sources = [
        cast(dict[str, object], item)["source"]
        for item in cast(list[dict[str, object]], inspect_info.get("sources") or [])
        if cast(dict[str, object], item).get("detected")
    ]
    selected_sources = detected_sources
    if selected_sources_cli:
        requested = list(dict.fromkeys(selected_sources_cli))
        unknown = [source for source in requested if source not in detected_sources]
        if unknown:
            raise click.UsageError(
                f"Requested source(s) not detected during setup: {', '.join(unknown)}"
            )
        selected_sources = requested
    elif not yes and detected_sources:
        selected_sources = choose_setup_sources_interactive(
            cast(list[dict[str, object]], inspect_info.get("sources") or [])
        )
    persist_selected_sources = bool(detected_sources or selected_sources_cli)

    render_section("Sources")
    if selected_sources:
        skipped_sources = [source for source in detected_sources if source not in selected_sources]
        console.print(f"  [green]✓[/green] {', '.join(selected_sources)}")
        if skipped_sources:
            console.print(f"  [dim]· skipped: {', '.join(skipped_sources)}[/dim]")
    elif detected_sources:
        console.print(f"  [dim]· none selected (skipped: {', '.join(detected_sources)})[/dim]")
    else:
        console.print("  [dim]· none detected[/dim]")

    render_section("Runtime")
    run_setup_stage("Checking Pi runtime…", ensure_setup_pi_runtime)

    render_section("Provider")
    has_provider = False
    interactive_provider_selected = False

    if cli_provider:
        try:
            provider = resolve_provider(cli_provider=cli_provider)
            has_provider = True
            console.print(f"  [green]✓[/green]  Provider: [bold]{provider.id}[/bold]")
        except ValueError as exc:
            raise click.UsageError(str(exc)) from exc
        except RuntimeError as exc:
            raise SykeAuthException(str(exc)) from exc
    elif not yes and sys.stdin.isatty():
        flow = run_interactive_provider_flow()
        has_provider = flow.status == "selected"
        interactive_provider_selected = has_provider
    elif cast(dict[str, object], inspect_info["provider"]).get("configured"):
        has_provider = True
    else:
        raise SykeAuthException(
            "Setup requires a configured provider. Run `syke setup auth set <provider> ... --use`, "
            "`syke setup auth login <provider> --use`, or rerun setup interactively."
        )

    if not has_provider:
        raise SykeAuthException(
            "Setup requires a configured provider. Run `syke setup auth set <provider> ... --use`, "
            "`syke setup auth login <provider> --use`, or rerun setup interactively."
        )

    provider_info = provider_payload(ctx.obj.get("provider"))
    if provider_info.get("configured") and not interactive_provider_selected:
        pid = cast(str, provider_info.get("id", "unknown"))
        mid = cast(str, provider_info.get("model", ""))
        auth = cast(str, provider_info.get("auth_source", ""))
        console.print(f"  [green]✓[/green] {pid}  {mid}  [dim]{auth}[/dim]")

    provider_id = cast(str | None, provider_info.get("id"))
    model_id = cast(str | None, provider_info.get("model"))
    if not provider_id or not model_id:
        raise SykeAuthException("Setup requires a provider and model before ingest can begin.")
    if not interactive_provider_selected:
        handshake = run_setup_stage(
            f"Verifying {provider_id}/{model_id}…",
            lambda: verify_setup_provider_connection(provider_id, model_id),
        )
        console.print(f"  [green]✓[/green] {provider_id}/{model_id} connected")
        if handshake:
            console.print(f"    [dim]{handshake}[/dim]")

    daemon_info = cast(dict[str, object], inspect_info["daemon"])
    if (
        not daemon_info.get("installable")
        and daemon_info.get("platform") == "Darwin"
        and _is_source_install()
    ):
        try:
            run_setup_stage(
                "Installing managed background-service build...",
                lambda: run_managed_checkout_install(
                    user_id=user_id,
                    installer="auto",
                    restart_daemon=False,
                    prompt=False,
                ),
            )
            daemon_info = setup_daemon_viability_payload()
        except click.ClickException as exc:
            daemon_info = {
                **daemon_info,
                "detail": str(exc),
                "remediation": (
                    "Install a managed build with `syke setup update` or fix the "
                    "local installer tooling, then rerun setup."
                ),
            }

    if not daemon_info.get("installable"):
        detail = daemon_info.get("detail") or "no supported background service is available"
        raise click.ClickException(f"Background service is required for setup: {detail}")

    if daemon_info.get("platform") == "Darwin":
        render_section("Files")
        console.print("  Normal folders under your home directory already work.")
        console.print("  macOS may now ask about Desktop, Documents, and Downloads.")
        console.print("  Choose Allow for folders you want background Syke to read.\n")
        filesystem_access = run_setup_stage(
            "Checking protected folders...",
            lambda: run_macos_filesystem_access_check(user_id),
        )
        _render_macos_filesystem_access(filesystem_access)

    if persist_selected_sources:
        set_selected_sources(user_id, selected_sources)

    source_inventory = {
        cast(str, s["source"]): s
        for s in cast(list[dict[str, object]], inspect_info.get("sources") or [])
    }
    total_files = 0
    for src in selected_sources:
        inv = source_inventory.get(src, {})
        files = cast(int, inv.get("files_found", 0))
        total_files += files
    est_minutes = max(2, total_files // 1500 + 3)
    estimate_method = "max(2, total_files // 1500 + 3)"

    _, log_path, launch_error = _begin_onboarding(
        user_id=user_id,
        selected_sources=selected_sources,
        total_files=total_files,
        estimated_minutes=est_minutes,
        estimate_method=estimate_method,
        persistence=cast(dict[str, object], daemon_info.get("persistence") or {}),
    )
    if launch_error:
        raise click.ClickException(f"Background launch failed: {launch_error}")

    console.print("\n[bold green]✓ Setup complete[/bold green]\n")

    render_section("Ready now")
    console.print('  syke ask "what am I working on?"')
    console.print('  syke record "TODO: finish the API endpoint"')
    console.print('  syke ask "what are my open TODOs this week?"')

    render_section("Building in background")
    for src in selected_sources:
        inv = source_inventory.get(src, {})
        files = cast(int, inv.get("files_found", 0))
        fmt = cast(str, inv.get("format_cluster", ""))
        unit = "db" if fmt == "sqlite" else "files"
        console.print(f"  [dim]…[/dim] {src}  {files:,} {unit}")
    console.print("  [dim]…[/dim] installing skill files to detected harnesses")
    console.print("  [dim]…[/dim] first daemon cycle will synthesize your memex")
    console.print("  [dim]…[/dim] background service is running")
    persistence = cast(dict[str, object], daemon_info.get("persistence") or {})
    if persistence.get("keeps_daemon_alive"):
        console.print(f"  [dim]…[/dim] {persistence.get('manager')} keeps Syke running if it exits")
    console.print(f"\n  [dim]Estimated: ~{est_minutes} minutes[/dim]")

    render_section("What happens next")
    console.print("  Syke watches your agent sessions across harnesses and builds")
    console.print("  a living memex called MEMEX — a map of your current work.")
    console.print("  Every connected harness gets a skill file and a live memex.")
    console.print()
    console.print("  [dim]Your agents already know how to use Syke via the skill file.[/dim]")
    console.print("  [dim]You can also use it directly:[/dim]")
    console.print()
    console.print('    syke ask "…"            [dim]deep recall across all sessions[/dim]')
    console.print('    syke record "…"         [dim]send evidence to the next synthesis[/dim]')
    console.print("    syke memex              [dim]read the current memex[/dim]")
    console.print("    syke trust status       [dim]check what's connected[/dim]")
    console.print("    syke peers pair         [dim]pair another machine, phone, or browser[/dim]")
    console.print("    syke peers join <code>  [dim]connect to an existing Syke mesh[/dim]")

    render_section("Monitor")
    console.print(f"  tail -f {log_path}")
    console.print("  syke trust status")
    console.print("  syke trust doctor")

    console.print()
    console.print("[dim]Try it now:[/dim]")
    console.print('  syke ask "what are my open threads?"')

    if sys.stdin.isatty() and not yes:
        click.pause("\nPress any key to close setup.")


@setup.command("harnesses")
@click.option("--fix", is_flag=True, help="Install/repair adapters, SKILL.md, and harness hooks")
@click.option("--json", "use_json", is_flag=True, help="Output structured JSON")
@click.pass_context
def setup_harnesses(ctx: click.Context, fix: bool, use_json: bool) -> None:
    """Audit or repair AI harness adapters, SKILL.md copies, and SessionStart/PreToolUse hooks."""
    from syke.distribution.context_files import _get_skill_content, install_skill
    from syke.distribution.hooks import audit_skills_and_hooks, install_harness_integrations
    from syke.observe.bootstrap import ensure_adapters
    from syke.runtime.workspace import WORKSPACE_ROOT

    repaired: list[str] = []
    adapter_results: list[dict[str, str]] = []
    skill_content = _get_skill_content()

    if fix:
        import logging

        quiet_loggers = [
            logging.getLogger("syke.observe"),
            logging.getLogger("syke.distribution"),
        ]
        prev_levels = [lg.level for lg in quiet_loggers]
        if use_json:
            for lg in quiet_loggers:
                lg.setLevel(logging.WARNING)
        try:
            WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)
            for res in ensure_adapters(WORKSPACE_ROOT):
                adapter_results.append(
                    {"source": res.source, "status": res.status, "detail": res.detail}
                )
                if res.status == "installed":
                    repaired.append(f"adapter:{res.source}")
            repaired.extend(str(p) for p in install_skill())
            repaired.extend(str(p) for p in install_harness_integrations(skill_content))
        finally:
            if use_json:
                for lg, prev in zip(quiet_loggers, prev_levels, strict=True):
                    lg.setLevel(prev)

    audit = audit_skills_and_hooks(skill_content)
    payload: dict[str, object] = {
        "ok": bool(audit.get("ok", True)),
        "expected_skill_sha": audit.get("expected_skill_sha"),
        "checks": audit.get("checks", []),
    }
    if fix:
        payload["repaired"] = repaired
        payload["adapters"] = adapter_results

    if use_json:
        click.echo(json.dumps(payload, indent=2))
    else:
        console.print(
            f"[bold]Syke Harnesses[/bold] "
            f"[dim](canonical SKILL.md sha256 {audit['expected_skill_sha']})[/dim]"
        )
        if fix:
            console.print(f"[green]✓[/green] Updated/installed {len(repaired)} item(s).")
        checks = cast(list[dict[str, object]], audit.get("checks") or [])
        for chk in checks:
            mark = "[green]✓[/green]" if chk.get("ok") else "[red]✗[/red]"
            console.print(f"  {mark} {chk['name']}: [dim]{chk['detail']}[/dim]")
        if not checks:
            console.print("  [dim]No supported harness directories detected.[/dim]")
        if not payload["ok"] and not fix:
            console.print("\n[dim]Run `syke setup harnesses --fix` to repair.[/dim]")

    if not payload["ok"]:
        ctx.exit(1)


@setup.command("update")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation prompt")
@click.option("--json", "use_json", is_flag=True, help="Output structured JSON")
@click.pass_context
def setup_update(ctx: click.Context, yes: bool, use_json: bool) -> None:
    """Update Syke (source checkout or PyPI), refresh harness skills/hooks, and restart daemon."""
    from syke.cli_commands.daemon import self_update
    from syke.distribution.context_files import _get_skill_content, install_skill
    from syke.distribution.hooks import install_harness_integrations

    user_id = ctx.obj["user"]
    mode = "source_checkout" if _is_source_install() else "package"
    if _is_source_install():
        run_managed_checkout_install(
            user_id=user_id,
            installer="auto",
            restart_daemon=True,
            prompt=not yes,
        )
    else:
        ctx.invoke(self_update, yes=yes)

    refreshed: list[str] = []
    try:
        skill_content = _get_skill_content()
        refreshed.extend(str(p) for p in install_skill())
        refreshed.extend(str(p) for p in install_harness_integrations(skill_content))
    except Exception:
        pass

    if use_json:
        click.echo(
            json.dumps(
                {
                    "ok": True,
                    "mode": mode,
                    "harnesses_refreshed": refreshed,
                },
                indent=2,
            )
        )
        return
    if refreshed:
        console.print(f"[green]✓[/green] Refreshed {len(refreshed)} harness file(s).")


@setup.group(
    "spaces",
    invoke_without_command=True,
    short_help="Manage isolated workspace Spaces (including local-only walls).",
)
@click.option("--json", "use_json", is_flag=True, help="Output configured Spaces as JSON")
@click.pass_context
def setup_spaces(ctx: click.Context, use_json: bool) -> None:
    """Manage workspace Spaces in ~/.syke/spaces.json (list, add, remove, check)."""
    if ctx.invoked_subcommand is None:
        ctx.invoke(setup_spaces_list, use_json=use_json)


@setup_spaces.command("list")
@click.option("--json", "use_json", is_flag=True, help="Output configured Spaces as JSON")
def setup_spaces_list(use_json: bool) -> None:
    """List all configured Spaces."""
    from syke.spaces import load_spaces, spaces_config_path

    home = Path.home()
    reg = load_spaces(home=home)
    cfg_path = spaces_config_path(home=home)
    items = [sp.to_dict() for sp in reg.spaces]

    if use_json:
        click.echo(
            json.dumps(
                {
                    "ok": True,
                    "path": str(cfg_path),
                    "count": len(items),
                    "spaces": items,
                },
                indent=2,
            )
        )
        return

    if not reg.spaces:
        console.print(
            "[dim]No Spaces configured. Add one with: "
            "syke setup spaces add <id> <root> [--local][/dim]"
        )
        return

    console.print(f"[bold]Syke Spaces[/bold]  [dim]({cfg_path})[/dim]")
    for sp in reg.spaces:
        mode = "[yellow]local-only[/yellow]" if sp.local_only else "[green]synced[/green]"
        console.print(f"  [bold]{sp.id}[/bold]  {sp.name}  ({mode})")
        for root in sp.roots:
            console.print(f"    [dim]{root}[/dim]")


@setup_spaces.command("add")
@click.argument("space_id")
@click.argument("root")
@click.option(
    "--root",
    "extra_roots",
    multiple=True,
    help="Additional root directory for this Space (repeatable)",
)
@click.option("--name", default=None, help="Display label for this Space (defaults to id)")
@click.option(
    "--local",
    "--local-only",
    "local_only",
    is_flag=True,
    help="Enforce strict local-only wall (never synced to peers or uploaded to cloud)",
)
@click.option("--json", "use_json", is_flag=True, help="Output structured JSON")
@click.pass_context
def setup_spaces_add(
    ctx: click.Context,
    space_id: str,
    root: str,
    extra_roots: tuple[str, ...],
    name: str | None,
    local_only: bool,
    use_json: bool,
) -> None:
    """Register or update a Space root (automatically migrates existing pins for --local)."""
    from syke.pages.store import migrate_local_only_pins
    from syke.spaces import add_space, spaces_config_path

    home = Path.home()
    all_roots = [root, *extra_roots]
    try:
        entry = add_space(
            space_id,
            all_roots,
            name=name,
            local_only=local_only,
            home=home,
        )
    except ValueError as exc:
        if use_json:
            click.echo(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            console.print(f"[red]Error:[/red] {exc}")
        ctx.exit(2)
        return

    migrated_pins = migrate_local_only_pins(home=home) if entry.local_only else 0
    cfg_path = spaces_config_path(home=home)

    if use_json:
        click.echo(
            json.dumps(
                {
                    "ok": True,
                    "space": entry.to_dict(),
                    "migrated_pins": migrated_pins,
                    "path": str(cfg_path),
                },
                indent=2,
            )
        )
        return

    mode = "local-only" if entry.local_only else "synced"
    console.print(f"[green]✓[/green] Saved Space [bold]{entry.id}[/bold] ({entry.name}) [{mode}]")
    for r in entry.roots:
        console.print(f"  root: [dim]{r}[/dim]")
    if migrated_pins > 0:
        console.print(
            f"  [yellow]migrated:[/yellow] marked {migrated_pins} "
            "existing saved page pin(s) as local_only"
        )


@setup_spaces.command("remove")
@click.argument("space_id")
@click.option("--json", "use_json", is_flag=True, help="Output structured JSON")
@click.pass_context
def setup_spaces_remove(ctx: click.Context, space_id: str, use_json: bool) -> None:
    """Remove a configured Space by id."""
    from syke.spaces import remove_space, spaces_config_path

    home = Path.home()
    removed = remove_space(space_id, home=home)
    if not removed:
        err_msg = f"No Space found with id {space_id!r}"
        if use_json:
            click.echo(json.dumps({"ok": False, "error": err_msg}, indent=2))
        else:
            console.print(f"[yellow]{err_msg}[/yellow]")
        ctx.exit(1)
        return

    if use_json:
        click.echo(
            json.dumps(
                {
                    "ok": True,
                    "removed": space_id.strip().lower(),
                    "path": str(spaces_config_path(home=home)),
                },
                indent=2,
            )
        )
        return
    console.print(f"[green]✓[/green] Removed Space [bold]{space_id.strip().lower()}[/bold]")


@setup_spaces.command("check")
@click.argument("path", required=False, default=None)
@click.option("--json", "use_json", is_flag=True, help="Output structured JSON")
def setup_spaces_check(path: str | None, use_json: bool) -> None:
    """Check which Space (if any) matches PATH (defaults to current working directory)."""
    from syke.spaces import has_symlink_component, load_spaces

    home = Path.home()
    target = Path(path).expanduser() if path else Path.cwd()
    resolved = Path(os.path.realpath(str(target)))
    reg = load_spaces(home=home)
    matched = reg.resolve_for_path(target)
    symlink_hit = has_symlink_component(target)

    payload: dict[str, object] = {
        "ok": True,
        "path": str(target),
        "resolved_path": str(resolved),
        "matched": matched is not None,
        "space": matched.to_dict() if matched is not None else None,
        "local_only": bool(matched and matched.local_only),
        "has_symlink_component": symlink_hit,
    }
    if use_json:
        click.echo(json.dumps(payload, indent=2))
        return

    if matched is None:
        console.print(f"[dim]No Space matched for {target}[/dim]")
        return

    mode = "[yellow]local-only[/yellow]" if matched.local_only else "[green]synced[/green]"
    console.print(f"[bold]{matched.id}[/bold] ({matched.name})  {mode}")
    console.print(f"  path: [dim]{resolved}[/dim]")
    if symlink_hit:
        console.print("  [yellow]note:[/yellow] path includes a symlink component")


@setup.group(
    "pi",
    invoke_without_command=True,
    short_help="Inspect or upgrade Syke's local Pi runtime.",
)
@click.option("--check", is_flag=True, help="Query npm for available Pi runtime updates")
@click.option("--json", "use_json", is_flag=True, help="Output structured JSON")
@click.pass_context
def setup_pi(ctx: click.Context, check: bool, use_json: bool) -> None:
    """Inspect or safely upgrade Syke's local Pi runtime (status, upgrade)."""
    if ctx.invoked_subcommand is None:
        ctx.invoke(setup_pi_status, check=check, use_json=use_json)


@setup_pi.command("status")
@click.option("--check", is_flag=True, help="Query npm for available Pi runtime updates")
@click.option("--json", "use_json", is_flag=True, help="Output structured JSON")
@click.pass_context
def setup_pi_status(ctx: click.Context, check: bool, use_json: bool) -> None:
    """Show installed Pi runtime version and optionally check npm for updates."""
    from syke.llm.pi_install import (
        PI_MIN_VERSION,
        PI_PACKAGE_VERSION,
        check_pi_updates,
        get_installed_pi_version,
    )

    installed = get_installed_pi_version()
    payload: dict[str, object] = {
        "ok": True,
        "installed": installed,
        "min_version": PI_MIN_VERSION,
        "baseline_version": PI_PACKAGE_VERSION,
    }
    if check:
        update_info = check_pi_updates()
        payload.update(
            {
                "ok": bool(update_info.get("ok")),
                "latest": update_info.get("latest"),
                "update_available": bool(update_info.get("update_available")),
                "dist_tags": update_info.get("dist_tags", {}),
                "error": update_info.get("error"),
            }
        )

    if use_json:
        click.echo(json.dumps(payload, indent=2))
        if not payload["ok"]:
            ctx.exit(1)
        return

    console.print("[bold]Syke Pi Runtime[/bold]")
    if installed:
        console.print(f"  installed: [cyan]{installed}[/cyan]  [dim](min {PI_MIN_VERSION})[/dim]")
    else:
        console.print("  installed: [yellow](not installed)[/yellow]")
    if check:
        if payload["ok"]:
            latest = payload.get("latest")
            if payload.get("update_available"):
                console.print(
                    f"  latest:    [green]{latest}[/green]  "
                    "[dim](run `syke setup pi upgrade` to update)[/dim]"
                )
            else:
                console.print(f"  latest:    [dim]{latest} (up to date)[/dim]")
        else:
            console.print(f"  [red]check failed:[/red] {payload.get('error')}")
            ctx.exit(1)


@setup_pi.command("upgrade")
@click.option(
    "--version",
    "target_version",
    default="latest",
    show_default=True,
    help="Target Pi semver or 'latest'",
)
@click.option("--json", "use_json", is_flag=True, help="Output structured JSON")
@click.pass_context
def setup_pi_upgrade(ctx: click.Context, target_version: str, use_json: bool) -> None:
    """Stage, smoke-test, and atomically upgrade Syke's local Pi runtime."""
    from syke.llm.pi_install import upgrade_pi_runtime

    result = upgrade_pi_runtime(target_version)
    if use_json:
        click.echo(json.dumps(result, indent=2))
        if not result.get("ok"):
            ctx.exit(1)
        return

    if result.get("ok"):
        console.print(f"[green]✓[/green] {result.get('message')}")
        return

    console.print(f"[red]✗[/red] {result.get('message')}")
    if result.get("error") and result.get("error") != result.get("message"):
        console.print(f"  [dim]{result.get('error')}[/dim]")
    ctx.exit(1)


@setup.group(
    "relay",
    short_help="Self-host your relay: owner key (id), switch to it (use), health (check).",
)
def setup_relay() -> None:
    """Self-host a relay in three steps: `id` prints your owner key for the relay's .env,
    `docker compose up -d` starts it on your server, and `use <url>` points this machine at it.
    """


def _relay_check_payload(relay_url: str) -> dict[str, object]:
    """Probe /healthz and whether the relay accepts this machine's key (never writes)."""
    from syke.cli_commands.config import _read_owner_pubkey_readonly
    from syke.net.blossom import BlossomClient, BlossomError
    from syke.net.keys import load_active_upload_identity, probe_relay_write_access

    owner_pubkey = _read_owner_pubkey_readonly()
    out: dict[str, object] = {
        "relay_url": relay_url,
        "owner_pubkey": owner_pubkey,
        "reachable": False,
        "health": None,
        "access": "skipped",
    }
    try:
        health = BlossomClient(relay_url).healthz()
    except BlossomError as exc:
        out["ok"] = False
        out["error"] = str(exc)
        out["hint"] = f"Is the relay running? Try: curl {relay_url}/healthz"
        return out
    out["reachable"] = True
    out["health"] = health

    if owner_pubkey:
        access, detail = probe_relay_write_access(relay_url, load_active_upload_identity())
        out["access"] = access
        if detail:
            out["access_detail"] = detail
    env_line = f"SYKE_OWNER_PUBKEYS={owner_pubkey or '<hex>'}"
    if health.get("owner_count") == 0:
        out["hint"] = f"The relay has no owner key yet. Set {env_line} in its .env and restart it."
    elif out["access"] == "restricted":
        out["hint"] = (
            f"The relay does not accept this machine's key. Add {env_line} on the relay, "
            "or pair this machine from one the relay already accepts."
        )
    elif out["access"] == "skipped":
        out["hint"] = "No owner key on this machine yet. Run: syke setup relay id"
    out["ok"] = out["access"] in {"authorized", "unknown"} and health.get("owner_count") != 0
    return out


def _print_relay_check(check: dict[str, object]) -> None:
    health = check.get("health") if isinstance(check.get("health"), dict) else {}
    if check.get("reachable"):
        console.print(
            f"  [green]✓[/green] reachable  [dim](syke-relay {health.get('version', '?')}, "
            f"{health.get('owner_count', '?')} owner key(s))[/dim]"
        )
    else:
        console.print(f"  [red]✗[/red] unreachable: {check.get('error')}")
    access = check.get("access")
    if access == "authorized":
        console.print("  [green]✓[/green] accepts this machine's key")
    elif access == "restricted":
        console.print(f"  [red]✗[/red] rejects this machine's key ({check.get('access_detail')})")
    elif access == "unknown":
        console.print("  [dim]· key check not supported by this relay[/dim]")
    elif access == "unreachable":
        console.print(f"  [red]✗[/red] key check failed: {check.get('access_detail')}")
    if check.get("hint"):
        console.print(f"  [yellow]→[/yellow] {check['hint']}")


@setup_relay.command("id")
@click.option("--json", "use_json", is_flag=True, help="Output structured JSON")
def setup_relay_id(use_json: bool) -> None:
    """Print your 64-hex owner pubkey for SYKE_OWNER_PUBKEYS (creates it on a fresh machine)."""
    from syke.cli_commands.config import _read_owner_pubkey_readonly
    from syke.net.keys import SELF_HOST_RELAY_GUIDE_URL, load_or_create_owner_identity

    owner_pubkey = _read_owner_pubkey_readonly()
    created = owner_pubkey is None
    if owner_pubkey is None:
        owner_pubkey = load_or_create_owner_identity().pubkey_hex
    env_line = f"SYKE_OWNER_PUBKEYS={owner_pubkey}"
    next_steps = [
        "docker compose up -d   (on your server, in deploy/relay, with this line in .env)",
        "syke setup relay use https://relay.example.com",
    ]
    if use_json:
        click.echo(
            json.dumps(
                {
                    "ok": True,
                    "owner_pubkey": owner_pubkey,
                    "created": created,
                    "env": env_line,
                    "guide_url": SELF_HOST_RELAY_GUIDE_URL,
                    "next_steps": next_steps,
                },
                indent=2,
            )
        )
        return
    # Plain echo: Rich would soft-wrap the 83-char line and break copy-paste.
    if created:
        click.echo("Created your Syke owner key.\n")
    click.echo("Owner pubkey (public, safe to paste anywhere):")
    click.echo(f"  {owner_pubkey}\n")
    click.echo("Add this line to your relay's .env:")
    click.echo(f"  {env_line}\n")
    click.echo("Next:")
    for step in next_steps:
        click.echo(f"  {step}")
    click.echo(f"Guide: {SELF_HOST_RELAY_GUIDE_URL}")


@setup_relay.command("use")
@click.argument("url")
@click.option("--viewer", default=None, help="Viewer URL (default: keep current)")
@click.option(
    "--public-url",
    default=None,
    help="Public pages base URL (default: <relay>/public when leaving the hosted relay)",
)
@click.option("--no-check", is_flag=True, help="Save without probing the relay")
@click.option("--json", "use_json", is_flag=True, help="Output structured JSON")
def setup_relay_use(
    url: str,
    viewer: str | None,
    public_url: str | None,
    no_check: bool,
    use_json: bool,
) -> None:
    """Point this machine at your relay (https:// or wss://) and check that it accepts you."""
    from syke.cli_commands.config import normalize_relay_url, require_http_url
    from syke.net.keys import (
        NetworkConfig,
        load_network_config,
        public_url_after_relay_switch,
        save_network_config,
    )

    relay = cast(str, normalize_relay_url(url, "URL"))
    require_http_url(viewer, "--viewer")
    require_http_url(public_url, "--public-url")

    cur = load_network_config()
    updated = NetworkConfig(
        relay_url=relay,
        viewer_url=viewer.strip().rstrip("/") if viewer else cur.viewer_url,
        public_url=(
            public_url.strip().rstrip("/")
            if public_url
            else public_url_after_relay_switch(
                old_relay=cur.relay_url, new_relay=relay, current_public=cur.public_url
            )
        ),
        backup_relays=cur.backup_relays,
        lan_peers=cur.lan_peers,
    )
    path = save_network_config(updated)
    payload: dict[str, object] = {
        "ok": True,
        "config_path": str(path),
        "relay_url": updated.relay_url,
        "viewer_url": updated.viewer_url,
        "public_url": updated.public_url,
    }
    env_relay = os.getenv("SYKE_RELAY_URL", "").strip().rstrip("/")
    if env_relay and env_relay != relay:
        payload["warning"] = f"SYKE_RELAY_URL={env_relay} is set and overrides this setting."
    if not no_check:
        payload["check"] = _relay_check_payload(relay)

    if use_json:
        click.echo(json.dumps(payload, indent=2))
        return
    console.print(f"[green]✓[/green] Using relay [bold]{updated.relay_url}[/bold]")
    console.print(f"  Public pages: {updated.public_url}")
    console.print(f"  Viewer:       {updated.viewer_url}")
    if payload.get("warning"):
        console.print(f"  [yellow]note:[/yellow] {payload['warning']}")
    check = payload.get("check")
    if isinstance(check, dict):
        _print_relay_check(check)


@setup_relay.command("check")
@click.option("--json", "use_json", is_flag=True, help="Output structured JSON")
@click.pass_context
def setup_relay_check(ctx: click.Context, use_json: bool) -> None:
    """Check the configured relay: reachable, accepts this machine's key, and your owner key."""
    from syke.net.keys import is_relay_configured, load_network_config

    relay_url = load_network_config().relay_url
    configured = is_relay_configured()
    payload: dict[str, object] = {"configured": configured, **_relay_check_payload(relay_url)}
    if not configured:
        payload["hint"] = (
            "No relay chosen yet, so this machine uses the default hosted relay, which only "
            "accepts its owner's devices. Self-host your own: syke setup relay id"
        )

    if use_json:
        click.echo(json.dumps(payload, indent=2))
    else:
        state = "" if configured else "  [dim](default, not chosen yet)[/dim]"
        console.print(f"[bold]Relay[/bold] {relay_url}{state}")
        _print_relay_check(payload)
        console.print(f"  Owner key: [dim]{payload.get('owner_pubkey') or '(none yet)'}[/dim]")
    if not payload.get("ok"):
        ctx.exit(1)


def _attach_setup_subcommands() -> None:
    from syke.cli_commands.auth import auth
    from syke.cli_commands.config import config
    from syke.cli_commands.daemon import daemon
    from syke.cli_commands.web import web

    setup.add_command(auth, name="auth")
    setup.add_command(daemon, name="daemon")
    setup.add_command(config, name="config")
    setup.add_command(web, name="web")


_attach_setup_subcommands()
