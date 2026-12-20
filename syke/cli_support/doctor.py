"""Doctor payload and rendering helpers for the Syke CLI."""

from __future__ import annotations

from typing import cast

from syke.cli_support.context import get_db
from syke.cli_support.daemon_state import daemon_payload
from syke.cli_support.providers import describe_provider, resolve_source
from syke.cli_support.render import console, print_check
from syke.daemon.ipc import daemon_ipc_status
from syke.health import evolution_trends as _evo_trends
from syke.health import memex_health as _memex_h
from syke.health import memory_health as _mem_h
from syke.health import synthesis_health as _syn_h
from syke.llm.env import evaluate_provider_readiness, resolve_provider
from syke.llm.pi_client import PI_BIN, get_pi_version
from syke.metrics import runtime_metrics_status
from syke.runtime.locator import (
    SYKE_BIN,
    describe_runtime_target,
    resolve_background_syke_runtime,
    resolve_syke_runtime,
)

# "idle" (6-24h since the last cycle) is normal for a laptop that slept
# overnight; the daemon catches up on wake. Only genuinely stale, degraded,
# or never-run synthesis is a doctor failure, matching the daemon's own view.
HEALTHY_SYNTHESIS_ASSESSMENTS = frozenset({"active", "recent", "idle"})


def synthesis_assessment_is_healthy(assessment: object) -> bool:
    return assessment in HEALTHY_SYNTHESIS_ASSESSMENTS


def build_doctor_payload(
    ctx,
    *,
    verify_filesystem: bool = False,
) -> dict[str, object]:
    from syke.config import user_syke_db_path

    user_id = ctx.obj["user"]
    payload: dict[str, object] = {
        "ok": True,
        "user": user_id,
        "checks": {},
        "memories": None,
        "memory_health": None,
    }

    def _add_check(key: str, label: str, ok: bool, detail: str, **extra: object) -> None:
        checks = cast(dict[str, dict[str, object]], payload["checks"])
        checks[key] = {"label": label, "ok": ok, "detail": detail, **extra}
        if not ok:
            payload["ok"] = False

    try:
        provider = resolve_provider(cli_provider=ctx.obj.get("provider"))
        source = resolve_source(ctx.obj.get("provider"))
        provider_info = describe_provider(provider.id, selection_source=source)
        provider_status = evaluate_provider_readiness(provider.id)
        detail = f"{provider.id} (source: {source})"
        if provider_status.detail:
            detail = f"{detail} — {provider_status.detail}"
        _add_check(
            "provider",
            "Provider",
            provider_status.ready,
            detail,
            provider=provider.id,
            source=source,
            base_url=provider_info.get("endpoint"),
            **({} if provider_status.ready else {"fix_command": "syke setup auth status --json"}),
        )
    except (ValueError, RuntimeError) as exc:
        _add_check(
            "provider",
            "Provider",
            False,
            str(exc),
            fix_command="syke setup auth status --json",
        )

    if PI_BIN.exists():
        try:
            ver = get_pi_version(install=False)
            _add_check("pi_runtime", "Pi runtime", True, f"v{ver} ({PI_BIN})", version=ver)
        except Exception as exc:
            _add_check("pi_runtime", "Pi runtime", False, f"binary exists but failed: {exc}")
    else:
        _add_check(
            "pi_runtime",
            "Pi runtime",
            False,
            "not installed — run 'syke setup' (requires Node.js)",
        )

    if PI_BIN.exists():
        try:
            get_pi_version(install=False, minimal_env=True)
            _add_check("pi_cold_start", "Pi cold-start", True, "minimal environment OK")
        except Exception as exc:
            _add_check(
                "pi_cold_start",
                "Pi cold-start",
                False,
                f"minimal environment failed: {exc}",
            )

    try:
        current_runtime = resolve_syke_runtime()
        _add_check("cli_runtime", "CLI runtime", True, describe_runtime_target(current_runtime))
    except Exception as exc:
        _add_check("cli_runtime", "CLI runtime", False, str(exc))

    try:
        background_runtime = resolve_background_syke_runtime()
        _add_check(
            "launcher",
            "Launcher",
            True,
            f"{SYKE_BIN} -> {describe_runtime_target(background_runtime)}",
            launcher=str(SYKE_BIN),
        )
    except Exception as exc:
        _add_check("launcher", "Launcher", False, f"{SYKE_BIN}: {exc}", launcher=str(SYKE_BIN))

    from syke.runtime.macos_filesystem_access import (
        macos_filesystem_access_status,
        run_macos_filesystem_access_check,
    )

    filesystem_access = (
        run_macos_filesystem_access_check(user_id)
        if verify_filesystem
        else macos_filesystem_access_status()
    )
    if filesystem_access.get("applicable"):
        fs_status = str(filesystem_access.get("status") or "not_checked")
        if fs_status == "blocked":
            fs_ok = False
            fs_detail = cast(str, filesystem_access.get("detail") or "protected folders blocked")
            fs_extra: dict[str, object] = {"fix_command": "syke trust doctor"}
        elif fs_status in {"not_checked", "stale"}:
            fs_ok = True
            fs_detail = f"{fs_status} — re-verify in a local macOS terminal: syke trust doctor"
            fs_extra = {"advisory": True}
        else:
            fs_ok = bool(filesystem_access.get("ok"))
            fs_detail = cast(str, filesystem_access.get("detail") or "verified")
            fs_extra = {}
        _add_check(
            "protected_folders",
            "Protected folders",
            fs_ok,
            fs_detail,
            status=fs_status,
            folders=filesystem_access.get("folders"),
            checked_at=filesystem_access.get("checked_at"),
            **fs_extra,
        )

    syke_db_path = user_syke_db_path(user_id)
    has_syke_db = syke_db_path.exists()
    _add_check(
        "syke_db",
        "Syke DB",
        has_syke_db,
        str(syke_db_path) if has_syke_db else "not found — run 'syke setup'",
        path=str(syke_db_path),
        **({} if has_syke_db else {"fix_command": "syke setup --agent"}),
    )

    daemon = daemon_payload()
    service = cast(dict[str, object], daemon.get("service") or {})
    daemon_running = bool(daemon.get("running"))
    daemon_ok = daemon_running and not bool(daemon.get("stale"))
    detail = cast(str, daemon.get("detail") or "not running — run 'syke setup daemon start'")
    if not daemon_running and not service.get("scheduled_only") and not daemon.get("registered"):
        detail = "not running — run 'syke setup daemon start'"
    _add_check(
        "daemon",
        "Daemon",
        daemon_ok,
        detail,
        pid=daemon.get("pid"),
        state=daemon.get("state"),
        manager=daemon.get("manager"),
        service=service,
        **({} if daemon_ok else {"fix_command": "syke setup daemon restart"}),
    )

    ipc = daemon_ipc_status(user_id)
    _add_check(
        "daemon_ipc",
        "Daemon IPC",
        bool(ipc["ok"]),
        cast(str, ipc["detail"]),
        **{k: v for k, v in ipc.items() if k not in {"ok", "detail"}},
    )

    metrics_status = runtime_metrics_status(user_id)
    file_logging = metrics_status["file_logging"]
    _add_check(
        "file_logging",
        "File logging",
        bool(file_logging["ok"]),
        cast(str, file_logging["detail"]),
        **{k: v for k, v in file_logging.items() if k not in {"ok", "detail"}},
    )
    session_history = metrics_status["session_history"]
    _add_check(
        "session_history",
        "Native Pi session history",
        bool(session_history["ok"]),
        cast(str, session_history["detail"]),
        **{k: v for k, v in session_history.items() if k not in {"ok", "detail"}},
    )

    # Harness accessibility — detect TCC or permission blocks
    try:
        import os as _os
        from pathlib import Path as _Path

        from syke.observe.catalog import active_sources, discovered_roots

        blocked: list[str] = []
        for spec in active_sources():
            for root in discovered_roots(spec):
                rp = _Path(root) if not isinstance(root, _Path) else root
                if rp.exists() and not _os.access(str(rp), _os.R_OK):
                    blocked.append(f"{spec.source}: {rp}")
        _add_check(
            "harness_access",
            "Harness access",
            len(blocked) == 0,
            "all harness roots readable" if not blocked else f"blocked: {', '.join(blocked)}",
        )
    except Exception as exc:
        _add_check("harness_access", "Harness access", False, f"check failed: {exc}")

    # Skills & harness hooks drift audit
    try:
        from syke.distribution.context_files import _get_skill_content
        from syke.distribution.hooks import audit_skills_and_hooks

        skills_audit = audit_skills_and_hooks(_get_skill_content())
        s_checks = cast(list[dict[str, object]], skills_audit.get("checks") or [])
        if not s_checks:
            _add_check("skills_hooks", "Skills & hooks", True, "no supported harnesses detected")
        else:
            passed = sum(1 for item in s_checks if item.get("ok"))
            failing = [str(item.get("name")) for item in s_checks if not item.get("ok")]
            s_ok = bool(skills_audit.get("ok"))
            s_detail = (
                f"{passed}/{len(s_checks)} harness checks OK"
                if s_ok
                else f"drift detected: {', '.join(failing)}"
            )
            extra_sk: dict[str, object] = {"checks": s_checks}
            if not s_ok:
                extra_sk["fix_command"] = "syke setup harnesses --fix"
            _add_check("skills_hooks", "Skills & hooks", s_ok, s_detail, **extra_sk)
    except Exception as exc:
        _add_check(
            "skills_hooks",
            "Skills & hooks",
            False,
            f"audit failed: {exc}",
            fix_command="syke setup harnesses --fix",
        )

    # Peer network mesh & outbox health (0 bytes if unpaired)
    try:
        from syke.net.devices import active_peer_pubkeys, load_devices_state
        from syke.net.keys import load_network_config
        from syke.net.outbox import NetOutboxDB

        devices = load_devices_state()
        active_peers = active_peer_pubkeys(devices)
        net_cfg = load_network_config()
        outbox = NetOutboxDB().snapshot_counts()
        dead = int(outbox.get("dead_letter_outbox", 0))
        pending = int(outbox.get("pending_outbox", 0))
        if not active_peers:
            _add_check(
                "network_mesh",
                "Network mesh",
                True,
                "dormant (0 paired peers, 0 bytes)",
                sync_active=False,
                paired_count=0,
            )
        else:
            mesh_ok = dead == 0
            mesh_detail = (
                f"{len(active_peers)} paired peer(s) · relay {net_cfg.relay_url}"
                + (f" · {pending} pending" if pending else "")
                + (f" · {dead} dead-letter" if dead else "")
            )
            extra_mesh: dict[str, object] = {
                "sync_active": True,
                "paired_count": len(active_peers),
                "relay_url": net_cfg.relay_url,
                "outbox": outbox,
            }
            if not mesh_ok:
                extra_mesh["fix_command"] = "syke peers sync"
            _add_check("network_mesh", "Network mesh", mesh_ok, mesh_detail, **extra_mesh)
    except Exception as exc:
        _add_check("network_mesh", "Network mesh", False, f"mesh check failed: {exc}")

    if has_syke_db:
        db = get_db(user_id)
        try:
            mh = _mem_h(db, user_id)
            payload["memories"] = mh["memories"]
            _add_check(
                "graph",
                "Graph",
                True,
                (
                    f"{mh['memories']} current memories, {mh['links']} current links, "
                    f"{mh['unlinked_pct']}% unlinked"
                ),
                assessment=mh["assessment"],
            )

            sh = _syn_h(db, user_id)
            syn_completed = sh.get("last_status") == "completed"
            syn_ok = synthesis_assessment_is_healthy(sh["assessment"]) or syn_completed
            syn_detail = (
                f"{sh['last_run_ago']} ({sh['assessment']})"
                if synthesis_assessment_is_healthy(sh["assessment"]) or not syn_completed
                else f"{sh['last_run_ago']} (completed, quiet)"
            )
            syn_extra: dict[str, object] = {"assessment": sh["assessment"]}
            if not syn_ok:
                syn_extra["fix_command"] = "syke memex refresh"
            _add_check(
                "synthesis",
                "Synthesis",
                syn_ok,
                syn_detail,
                **syn_extra,
            )

            mx = _memex_h(db, user_id)
            mx_assessment = str(mx.get("assessment") or "unknown")
            mx_ok = mx_assessment in ("fresh", "healthy", "ok", "quiet")
            mx_detail = (
                f"{mx['lines']} lines, last moved {mx['updated_ago']} (quiet)"
                if mx_assessment == "quiet"
                else f"{mx['lines']} lines, updated {mx['updated_ago']} ({mx_assessment})"
            )
            mx_extra: dict[str, object] = {"assessment": mx_assessment}
            if not mx_ok:
                mx_extra["fix_command"] = "syke memex refresh"
            _add_check(
                "memex",
                "Memex",
                mx_ok,
                mx_detail,
                **mx_extra,
            )

            ev = _evo_trends(db, user_id)

            payload["memory_health"] = {
                "graph": mh,
                "synthesis": sh,
                "memex": mx,
                "accepted_changes": ev,
            }
        finally:
            db.close()

    return payload


def render_doctor_payload(payload: dict[str, object]) -> None:
    user_id = cast(str, payload["user"])
    console.print(f"[bold]Syke Doctor[/bold]  ·  user: {user_id}\n")

    checks = cast(dict[str, dict[str, object]], payload["checks"])
    provider_check = checks.get("provider")
    if provider_check:
        print_check(
            cast(str, provider_check["label"]),
            bool(provider_check["ok"]),
            cast(str, provider_check["detail"]),
        )
        base_url = provider_check.get("base_url")
        if isinstance(base_url, str) and base_url:
            console.print(f"         Base URL: {base_url}")
        prov_fix = provider_check.get("fix_command")
        if not provider_check.get("ok") and isinstance(prov_fix, str) and prov_fix:
            console.print(f"         [dim]Fix: {prov_fix}[/dim]")

    for key in (
        "pi_runtime",
        "pi_cold_start",
        "cli_runtime",
        "launcher",
        "protected_folders",
        "syke_db",
        "daemon",
        "daemon_ipc",
        "session_history",
        "file_logging",
        "harness_access",
        "skills_hooks",
        "network_mesh",
    ):
        check = checks.get(key)
        if check:
            print_check(cast(str, check["label"]), bool(check["ok"]), cast(str, check["detail"]))
            fix_cmd = check.get("fix_command")
            if not check.get("ok") and isinstance(fix_cmd, str) and fix_cmd:
                console.print(f"         [dim]Fix: {fix_cmd}[/dim]")

    if payload.get("memories") is not None:
        console.print(f"  Memories: {payload['memories']}")
        console.print("\n  [bold]Memory Health[/bold]")
        for key in ("graph", "synthesis", "memex"):
            check = checks.get(key)
            if check:
                print_check(
                    cast(str, check["label"]),
                    bool(check["ok"]),
                    cast(str, check["detail"]),
                )
                fix_cmd = check.get("fix_command")
                if not check.get("ok") and isinstance(fix_cmd, str) and fix_cmd:
                    console.print(f"         [dim]Fix: {fix_cmd}[/dim]")
