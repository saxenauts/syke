"""Construct Syke's installed self-model and per-operation context.

Pi receives the stable ``syke_self`` resource as its system prompt. Each fresh
operation is ordered strictly Cold -> Warm -> Hot for prompt-cache stability:
static contract -> stable memory/notes -> volatile live telemetry -> this run.
"""

from __future__ import annotations

import json
import logging
import socket
from datetime import datetime
from pathlib import Path

from syke.control import pending_records
from syke.memory.learned import render_operating_notes_block
from syke.memory.memex_budget import MEMEX_TOKEN_LIMIT, measure_memex
from syke.net.peer_state import read_paired_peers_readonly

logger = logging.getLogger(__name__)

PENDING_OVERLAY_MAX_RECORDS = 15
PENDING_OVERLAY_MAX_CHARS = 3000
PENDING_OVERLAY_ITEM_MAX_CHARS = 400


def format_now_for_prompt(dt: datetime) -> str:
    """Format an authoritative reference time in the host timezone."""
    local_dt = dt.astimezone()
    tz_name = local_dt.tzname() or "local"
    offset = local_dt.utcoffset()
    offset_minutes = int(offset.total_seconds() / 60) if offset is not None else 0
    utc_sign = "+" if offset_minutes >= 0 else "-"
    utc_hours, utc_minutes = divmod(abs(offset_minutes), 60)
    utc_offset = f"UTC{utc_sign}{utc_hours}"
    if utc_minutes:
        utc_offset += f":{utc_minutes:02d}"
    return f"{local_dt.strftime('%Y-%m-%d %H:%M')} {tz_name} ({utc_offset})"


def _build_memex_block(
    db,
    user_id: str,
    *,
    context: str = "ask",
) -> str:
    """Render the current MEMEX under its size and change rules."""
    content = "No current MEMEX is available. Reconstruct only what this operation requires."
    tokens = 0
    try:
        from syke.memory.memex import get_memex_for_injection

        raw = get_memex_for_injection(db, user_id, context=context)
        if raw and raw.strip():
            content = raw.strip()
            tokens = int(measure_memex(content)["tokens"])
    except Exception:
        if context != "ask":
            # Synthesis must not be told to reconstruct MEMEX because a read
            # failed; that would invite rewriting accepted state. Fail closed.
            raise
        logger.warning("Unable to render the accepted MEMEX", exc_info=True)

    return f"""# MEMEX

Your map: {tokens:,} / {MEMEX_TOKEN_LIMIT:,} tokens. That is a hard limit; the host rejects a run \
that leaves it over. It points into your memories and their evidence, and how it is organized \
is yours. Change it when its meaning changes, not to advance a timestamp, mirror telemetry, or \
show activity. Where it matters for trust, note when the evidence was last checked.

{content}
"""


def _build_self_view_block(
    db,
    user_id: str,
    workspace_root: Path,
    session_dir: Path | None,
    *,
    context: str,
    home: Path | None,
    selected_sources: tuple[str, ...] | None,
    remote_readonly: bool = False,
    workspace_ro: bool = False,
    include_live_telemetry: bool = False,
    allow_remember: bool = False,
) -> tuple[str, bool]:
    """Build the host-established static self-observation without blocking a cycle."""
    try:
        from syke.runtime.self_view import build_self_view

        extra_kwargs: dict[str, object] = {}
        if allow_remember:
            extra_kwargs["allow_remember"] = True
        return (
            build_self_view(
                db,
                user_id,
                workspace_root=workspace_root,
                session_dir=session_dir,
                context=context,
                home=home,
                selected_sources=selected_sources,
                remote_readonly=remote_readonly,
                workspace_ro=workspace_ro,
                include_live_telemetry=include_live_telemetry,
                **extra_kwargs,
            ),
            True,
        )
    except Exception:
        logger.warning("Unable to build Syke self-observation", exc_info=True)
        return (
            """# Self-observation

Self-observation could not be built for this run. Treat Syke's current condition and
evidence routes as unknown rather than healthy.
""",
            False,
        )


def _build_live_telemetry_block(
    db,
    user_id: str,
    workspace_root: Path,
    session_dir: Path | None,
    *,
    home: Path | None,
) -> str:
    """Build volatile live telemetry cleanly (placed after Cold/Warm sections)."""
    try:
        from syke.runtime.self_view import build_live_telemetry

        return build_live_telemetry(
            db,
            user_id,
            workspace_root=workspace_root,
            session_dir=session_dir,
            home=home,
        )
    except Exception:
        logger.warning("Unable to build Syke live telemetry", exc_info=True)
        return ""


def render_pending_records_overlay(
    control_dir: Path,
    *,
    max_records: int = PENDING_OVERLAY_MAX_RECORDS,
    max_chars: int = PENDING_OVERLAY_MAX_CHARS,
    space_id: str | None = None,
    allow_local_only: bool = True,
) -> str:
    """Render unacknowledged `control/records/` notes for immediate visibility during asks.

    Strictly read-only and fail-open. Returns an empty string when no pending notes exist.
    When ``allow_local_only`` is False (remote/phone/cross-machine asks), omits any record
    tagged ``local_only=True``. When ``space_id`` is provided, keeps matching space records
    plus untagged default records.
    """
    try:
        records = pending_records(control_dir)
    except Exception:
        logger.debug("Unable to read pending records overlay from %s", control_dir, exc_info=True)
        return ""
    if not records:
        return ""

    filtered: list[dict] = []
    for rec in records:
        rec_local_only = bool(rec.get("local_only"))
        rec_space = str(rec.get("space_id") or "").strip() or None
        if not allow_local_only and rec_local_only:
            continue
        if space_id is not None:
            if rec_space is not None and rec_space != space_id:
                continue
        elif rec_local_only and rec_space is not None:
            # Never bleed a local_only project record into the general personal view unless asked in that space.
            continue
        filtered.append(rec)
    records = filtered
    if not records:
        return ""

    total_count = len(records)
    recent = records[-max_records:] if max_records > 0 else []
    header = (
        "# Recent notes (since last wake)\n\n"
        "Unacknowledged notes saved since the last completed wake:"
    )
    budget = max(200, int(max_chars)) - len(header) - 80

    selected_lines: list[str] = []
    used = 0
    for record in reversed(recent):
        payload = " ".join(str(record.get("payload") or "").split())
        if not payload:
            continue
        if len(payload) > PENDING_OVERLAY_ITEM_MAX_CHARS:
            payload = payload[: PENDING_OVERLAY_ITEM_MAX_CHARS - 1].rstrip() + "…"
        raw_ts = str(record.get("received_at") or "").strip()
        ts_short = raw_ts[:16].replace("T", " ") if raw_ts else "recent"
        line = f"- [{ts_short}] {payload}"
        line_cost = len(line) + 1
        if used + line_cost > budget:
            if not selected_lines and budget >= 40:
                selected_lines.append(line[: budget - 1].rstrip() + "…")
            break
        selected_lines.append(line)
        used += line_cost

    if not selected_lines:
        return ""

    selected_lines.reverse()
    lines = [header, *selected_lines]
    if len(selected_lines) < total_count:
        lines.append(
            f"_(Showing latest {len(selected_lines)} of {total_count} unacknowledged notes.)_"
        )
    return "\n".join(lines)


def _build_peer_awareness_lines(
    *,
    home: Path | None,
    hop_count: int,
    live_chat: bool = False,
) -> list[str]:
    """Render concise dynamic peer awareness only when askable sibling peers are paired."""
    peers = read_paired_peers_readonly(home=home, askable_only=True)
    if not peers:
        return []
    base = (home or Path.home()).expanduser().resolve()
    mesh_peers_dir = base / ".syke" / "mesh" / "peers"
    listed = ", ".join(f"{p['name']} ({p['liveness']})" for p in peers[:8])
    lines = [f"- Paired peers: {listed}."]
    if hop_count < 2:
        if live_chat:
            lines.append(
                f"- Peer context: if the question asks about something missing locally, check "
                f"{mesh_peers_dir}/ first and delegate live peer asks via "
                '`spawn_worker(on_peer="<peer>")` rather than blocking live chat.'
            )
        else:
            lines.append(
                f"- Peer context: if the question asks about something missing locally, check "
                f'{mesh_peers_dir}/ first and optionally delegate live via `syke ask --on <peer> "<question>"` '
                "(or `syke peers --json`)."
            )
    else:
        lines.append(
            f"- Peer context: peer delegation hop limit reached; check "
            f"{mesh_peers_dir}/ for cached peer summaries only."
        )
    return lines


def _resolve_machine_name(home: Path | None = None) -> str:
    """Resolve this machine's display name from devices.json, falling back to hostname.

    Strictly read-only and fail-open. Never falls back to the Unix login username.
    """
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
        host = " ".join(socket.gethostname().split(".")[0].split()).strip()[:64]
        if host:
            return host
    except OSError:
        pass
    return "this-machine"


def _sanitize_meta_attr(value: str) -> str:
    """Keep XML-style <turn_meta> attribute values single-line and well-formed."""
    cleaned = " ".join(str(value or "").split()).strip()
    return cleaned.replace('"', "").replace("<", "").replace(">", "")[:64]


def _format_time_limit(time_limit_s: float | None) -> str:
    if time_limit_s is None or time_limit_s <= 0:
        return ""
    seconds = float(time_limit_s)
    shown = f"{int(seconds):,}" if seconds.is_integer() else f"{seconds:,.1f}"
    return f"Time limit: {shown} s. "


def _build_operation_block(
    *,
    context: str,
    operation_id: str | None,
    now: str,
    condition: str,
    incoming_records: str,
    answer_obligation: str | None,
    first_run_guidance: str,
    additional_guidance: str,
    time_limit_s: float | None = None,
    remote_readonly: bool = False,
    workspace_ro: bool = False,
    allow_remember: bool = False,
    hop_count: int = 0,
    sender_name: str | None = None,
    home: Path | None = None,
    recent_notes_overlay: str = "",
) -> str:
    """Render what this run is, when it is, and how long it has.

    A replay renders exactly as a wake: nothing tells the agent it is a replay.
    """
    limit = _format_time_limit(time_limit_s)
    clock = f"- Now: {now}. Use this, not the system clock, for today and for relative dates."
    operation = operation_id or "unavailable"
    extra = (
        f"\n\n## Additional guidance\n\n{additional_guidance.strip()}"
        if additional_guidance.strip()
        else ""
    )

    if context == "ask":
        question = answer_obligation.strip() if answer_obligation else ""
        question_text = f"\n\nQuestion: {question}" if question else ""
        machine_name = _resolve_machine_name(home=home)
        machine_line = f"\n- Machine: this machine is `{machine_name}`."
        clean_sender = " ".join(str(sender_name or "").split()).strip()[:64]
        device_line = f"\n- Device: {clean_sender}" if clean_sender else ""
        if remote_readonly and allow_remember:
            write_line = (
                f"- {limit}Live own-device remote session: workspace files and `syke.db` are "
                "read-only directly, but you can call `syke_remember` to persist todos, notes, "
                "or decisions immediately into the write-ahead record log (and `syke page save` "
                "to pin an HTML page to your own devices)."
            )
        elif remote_readonly:
            write_line = (
                f"- {limit}Live read-only chat from a paired device: workspace and syke.db writes "
                "are disabled during remote asks (do not attempt to write files or save memories; "
                "the next wake reads this session if anything needs recording)."
            )
        elif workspace_ro:
            write_line = (
                f"- {limit}Workspace and `syke.db` are read-only during asks: do not try to write "
                "workspace files or modify `syke.db` directly. If a durable fact, preference, or "
                "decision needs saving, call `syke_remember` (consolidation folds it into "
                "`syke.db`)."
            )
        else:
            write_line = (
                f"- {limit}What you write during an ask stays; nothing is checked or rolled back."
            )
        peer_lines = _build_peer_awareness_lines(home=home, hop_count=hop_count)
        peer_block = ("\n" + "\n".join(peer_lines)) if peer_lines else ""
        overlay_text = f"\n\n{recent_notes_overlay.strip()}" if recent_notes_overlay.strip() else ""
        return f"""# This run

- Kind: ask
- Operation ID: {operation}
{clock}{machine_line}{device_line}
{write_line}{peer_block}{question_text}

Someone is waiting. Answer from what you already know first, and look further into sources only \
when the question needs it.{extra}{overlay_text}
"""

    records = incoming_records.strip()
    records_text = f"\n\n{records}" if records else ""
    bootstrap = (
        f"\n\n## First run\n\n{first_run_guidance.strip()}" if first_run_guidance.strip() else ""
    )
    return f"""# This run

- Kind: wake
- Operation ID: {operation}
{clock}
- {limit}If the run times out, fails, or is rejected, graph and MEMEX changes go back to where \
they were when this run started. Files in your workspace, including OPERATING.md and your \
skills, stay, so keep what you learn there, as a note or as a skill.
- Condition: {condition}

No one is waiting. The host doesn't track what changed in your sources, so an empty list of \
records doesn't mean nothing changed. Bring your picture up to date with what changed since your \
last run, and keep what you learned doing it. If you are blocked or run out of time, write down \
the blocker and where the evidence is so the next run can pick it up.
When a wake finds something that genuinely warrants following up or pinging the person (for \
example a finished check on a held todo, a time-sensitive blocker, burn rate pacing toward the \
monthly budget cap, or an HTML page ready for their phone), you may stage up to 3 post-commit \
JSON files in `outbox/*.json` inside your workspace (`{{"type": "thread_post", "text": "...", \
"notify": true}}`, `{{"type": "page_save", "path": "...", "title": "..."}}`, or \
`{{"type": "spawn_worker", "task": "...", "on_peer": "<optional>", "notify": false}}`). They run \
only if this wake commits cleanly, and never touch outside-world hosts or public sharing. Setting \
`"notify": true` wakes the user's phone and shows the decrypted message you wrote on their lock \
screen — stay silent by default (`"notify": false`) and learn their interruption bar in \
`OPERATING.md`.{records_text}{bootstrap}{extra}
"""


def build_prompt(
    workspace_root: Path,
    db=None,
    user_id: str | None = None,
    *,
    now: str,
    home: Path | None = None,
    context: str = "ask",
    synthesis_path: Path | None = None,
    selected_sources: tuple[str, ...] | None = None,
    session_dir: Path | None = None,
    include_memex: bool = True,
    include_self_view: bool = True,
    operation_id: str | None = None,
    condition: str = "ordinary",
    incoming_records: str = "",
    answer_obligation: str | None = None,
    first_run_guidance: str = "",
    time_limit_s: float | None = None,
    remote_readonly: bool = False,
    workspace_ro: bool = False,
    allow_remember: bool = False,
    hop_count: int = 0,
    sender_name: str | None = None,
    include_pending_records: bool = True,
    include_live_telemetry: bool = True,
) -> str:
    """Assemble the dynamic sections supplied to a fresh Syke operation.

    Ordering is strictly Cold -> Warm -> Hot for prompt prefix cache stability:
      - Synthesis wakes: static contract -> # Operating notes -> # MEMEX -> # Live state -> # This run
      - Local writable asks: static contract -> # MEMEX -> # Operating notes -> # Live state -> # This run
      - Local read-only asks (workspace_ro=True): static contract (RO workspace, network open) ->
        # MEMEX -> # Operating notes -> optional # Live state -> # This run
      - Remote read-only asks: static contract (RO workspace, network off) -> # MEMEX ->
        # Operating notes -> # This run (omitting volatile live telemetry).
    """
    blocks: list[str] = []
    self_view_ok = False
    effective_workspace_ro = context == "ask" and workspace_ro and not remote_readonly

    # 1. Cold: static contract (cache-stable across runs)
    if include_self_view and db is not None and user_id:
        static_block, self_view_ok = _build_self_view_block(
            db,
            user_id,
            workspace_root,
            session_dir,
            context=context,
            home=home,
            selected_sources=selected_sources,
            remote_readonly=remote_readonly,
            workspace_ro=effective_workspace_ro,
            include_live_telemetry=False,
            allow_remember=allow_remember,
        )
        blocks.append(static_block)
    elif include_self_view:
        blocks.append(
            """# Self-observation

Self-observation is unavailable because no bound graph and person were supplied to this
prompt construction.
"""
        )

    # 2. Warm: stable memory & operating notes (OPERATING.md is shown in every run)
    if context == "ask":
        if include_memex and db is not None and user_id:
            blocks.append(_build_memex_block(db, user_id, context=context))
        if db is not None and user_id:
            blocks.append(render_operating_notes_block(workspace_root))
    else:
        if db is not None and user_id:
            blocks.append(render_operating_notes_block(workspace_root))
        if include_memex and db is not None and user_id:
            blocks.append(_build_memex_block(db, user_id, context=context))

    # 3. Hot telemetry: workspace sizes, graph counts, recent wakes/asks.
    # Omitted on remote asks and whenever include_live_telemetry=False (live asks save ~988ms).
    if (
        include_live_telemetry
        and include_self_view
        and self_view_ok
        and db is not None
        and user_id
        and not (context == "ask" and remote_readonly)
    ):
        live_block = _build_live_telemetry_block(
            db,
            user_id,
            workspace_root,
            session_dir,
            home=home,
        )
        if live_block.strip():
            blocks.append(live_block)

    # 4. Hot tail: this run + immediate pending_records() overlay for asks
    recent_notes_overlay = ""
    if context == "ask" and include_pending_records:
        control_dir = (
            session_dir.expanduser().resolve().parent
            if session_dir is not None
            else workspace_root.expanduser().resolve().parent / "control"
        )
        recent_notes_overlay = render_pending_records_overlay(
            control_dir,
            allow_local_only=not remote_readonly,
        )

    guidance = ""
    if synthesis_path is not None and synthesis_path.exists():
        guidance = synthesis_path.read_text(encoding="utf-8").strip()
    blocks.append(
        _build_operation_block(
            context=context,
            operation_id=operation_id,
            now=now,
            condition=condition,
            incoming_records=incoming_records,
            answer_obligation=answer_obligation,
            first_run_guidance=first_run_guidance,
            additional_guidance=guidance,
            time_limit_s=time_limit_s,
            remote_readonly=remote_readonly,
            workspace_ro=workspace_ro,
            allow_remember=allow_remember,
            hop_count=hop_count,
            sender_name=sender_name,
            home=home,
            recent_notes_overlay=recent_notes_overlay,
        )
    )

    return "\n\n".join(block for block in blocks if block.strip())


def _read_space_memex_section(
    workspace_root: Path,
    space_id: str | None,
    *,
    allow_local_only: bool = True,
) -> tuple[str | None, str]:
    """Return optional ``(space_label, space_memex_text)`` when a Space MEMEX exists."""
    if not space_id:
        return None, ""
    try:
        from syke.memory.learned import read_regular_text
        from syke.spaces import load_spaces

        cfg = load_spaces()
        sp = cfg.get_space(space_id)
        if sp is None:
            return None, ""
        if sp.local_only and not allow_local_only:
            return None, ""
        if sp.local_only:
            memex_path = workspace_root / "spaces" / sp.id / "MEMEX.md"
        else:
            memex_path = workspace_root / "memex" / "spaces" / f"{sp.id}.md"
        if not memex_path.is_file():
            return sp.name, ""
        text = read_regular_text(memex_path).strip()
        return sp.name, text
    except Exception:
        return None, ""


def build_foreground_turn_bundle(
    workspace_root: Path,
    db=None,
    user_id: str | None = None,
    *,
    question: str,
    now: str,
    home: Path | None = None,
    session_dir: Path | None = None,
    selected_sources: tuple[str, ...] | None = None,
    remote_readonly: bool = False,
    allow_remember: bool | None = None,
    hop_count: int = 0,
    sender_name: str | None = None,
    space_id: str | None = None,
    time_limit_s: float | None = None,
    active_workers_summary: str = "",
) -> dict[str, object]:
    """Build a compaction-safe 3-band prompt bundle for interactive live chat.

    - Band 0 (`custom_prompt`): Static role-neutral Syke identity (from `syke_self.md`).
    - Band 1 (`sections["syke_memory"]`): Cache-stable named system section holding:
      1. `build_static_contract(...)` (truthful paths, schema, sources, sandbox limits)
      2. Factual live chat substrate (machine name, live tools, paired peers / cache)
      3. `OPERATING.md` (Syke's own self-learned operating notes)
      4. `## MEMEX` (+ optional `## Space MEMEX (<title>)`)
    - Band 2 (`user_message`): Concise per-turn delta (`<turn_meta>`, optional
      `<active_workers>`, optional pending records, "Someone is waiting.", and the question)
      so consecutive turns in a persistent thread hit >=95% KV cache.
    """
    syke_self_path = Path(__file__).parent / "syke_self.md"
    custom_prompt = (
        syke_self_path.read_text(encoding="utf-8").strip()
        if syke_self_path.is_file()
        else "You are Syke, the psyche of this machine. You are one continuous agent."
    )

    effective_allow_remember = (
        (not remote_readonly) if allow_remember is None else bool(allow_remember)
    )
    static_contract = ""
    if db is not None and user_id:
        try:
            from syke.runtime.self_view import build_static_contract

            static_contract = build_static_contract(
                db,
                user_id,
                workspace_root=workspace_root,
                session_dir=session_dir,
                context="ask",
                home=home,
                selected_sources=selected_sources,
                remote_readonly=remote_readonly,
                workspace_ro=True,
                allow_remember=effective_allow_remember,
            )
        except Exception:
            logger.warning("Unable to build static contract for foreground turn", exc_info=True)

    memex_body = ""
    if db is not None and user_id:
        try:
            from syke.memory.memex import get_memex_for_injection

            raw = get_memex_for_injection(db, user_id, context="ask")
            if raw and raw.strip():
                memex_body = raw.strip()
        except Exception:
            logger.warning("Unable to read MEMEX for foreground turn", exc_info=True)

    space_label, space_memex = _read_space_memex_section(
        workspace_root,
        space_id,
        allow_local_only=not remote_readonly,
    )

    base_home = (home or Path.home()).expanduser().resolve()
    mesh_peers_dir = base_home / ".syke" / "mesh" / "peers"
    machine_name = _resolve_machine_name(home=home)
    peers = read_paired_peers_readonly(home=home, askable_only=True)

    substrate_lines = [
        "## Live Chat",
        f"- Machine: this machine is `{machine_name}`.",
    ]
    if not remote_readonly:
        substrate_lines.append(
            "- `syke_remember`: saves a note for background consolidation into `syke.db`."
        )
    elif effective_allow_remember:
        substrate_lines.append(
            "- Remote own-device session: workspace files and `syke.db` are read-only directly "
            "and local-only spaces are excluded, while `syke_remember` saves todos/notes "
            "immediately into the write-ahead record log and `syke page save` pins HTML pages "
            "to your paired devices."
        )
    else:
        substrate_lines.append(
            "- Remote paired-device session: read-only, local-only spaces excluded, "
            "`syke_remember` unavailable."
        )
    if hop_count < 2:
        substrate_lines.append(
            "- `spawn_worker`: delegates background tasks, untrusted content "
            '(`untrusted: true`), or live peer queries (`spawn_worker(on_peer="<peer>")`). '
            "Keep `wait: false` in live chat so you reply immediately and the result streams "
            "back into this thread when ready."
        )
    else:
        substrate_lines.append(
            "- `spawn_worker`: delegates local background tasks or untrusted content "
            "(`untrusted: true`)."
        )
        substrate_lines.append(
            f"- Peer delegation: hop limit reached; check cached peer summaries in "
            f"`{mesh_peers_dir}/` only."
        )
    substrate_lines.append(
        f"- `syke_runtime`: inspect active provider/model/Pi version and available catalog models "
        f"on THIS machine (`{machine_name}`) (read-only, no secrets), or propose a human-approved "
        "card in chat to switch models, add a custom provider/cluster, start OAuth login, or "
        "upgrade Pi here. To inspect or change another paired machine, ask the user to switch "
        "their chat target directly to that machine rather than delegating `syke_runtime` through "
        "`spawn_worker`. Also supports `propose_update_config` for Syke config settings "
        "(`ask.interactive_timeout`, `ask.timeout`, `ask.thinking_level`, `synthesis.thinking_level`, "
        "`daemon.interval`)."
    )
    if peers:
        peer_names = ", ".join(p["name"] for p in peers[:8])
        substrate_lines.append(f"- Paired peers: {peer_names}.")
        if hop_count < 2:
            substrate_lines.append(
                f"- Cached peer summaries: `{mesh_peers_dir}/`; live peer delegation uses "
                '`spawn_worker(on_peer="<peer>")`.'
            )

    operating_notes_block = render_operating_notes_block(workspace_root)

    band1_parts: list[str] = []
    if static_contract.strip():
        band1_parts.append(static_contract.strip())
    band1_parts.append("\n".join(substrate_lines))
    if operating_notes_block.strip():
        band1_parts.append(operating_notes_block.strip())
    if memex_body:
        band1_parts.append(f"## MEMEX\n\n{memex_body}")
    if space_memex:
        title = space_label or space_id or "Space"
        band1_parts.append(f"## Space MEMEX ({title})\n\n{space_memex}")

    syke_memory_section = "\n\n".join(band1_parts)

    # Band 2: concise tail-only per-turn delta (never busts Band 0/1 cache!)
    meta_attrs = [f'now="{now}"', f'machine="{_sanitize_meta_attr(machine_name)}"']
    if sender_name:
        clean_sender = " ".join(str(sender_name).split()).strip()[:64]
        if clean_sender:
            meta_attrs.append(f'device="{_sanitize_meta_attr(clean_sender)}"')
    if space_id:
        meta_attrs.append(f'space="{_sanitize_meta_attr(space_id)}"')
    if peers:
        peer_str = ", ".join(f"{p['name']}:{p['liveness']}" for p in peers[:6])
        meta_attrs.append(f'peers="{_sanitize_meta_attr(peer_str)}"')
    if time_limit_s and time_limit_s > 0:
        meta_attrs.append(f'time_limit_s="{int(time_limit_s)}"')

    control_dir = (
        session_dir.expanduser().resolve().parent
        if session_dir is not None
        else workspace_root.expanduser().resolve().parent / "control"
    )
    pending_overlay = render_pending_records_overlay(
        control_dir,
        space_id=space_id,
        allow_local_only=not remote_readonly,
    )

    user_parts = [f"<turn_meta {' '.join(meta_attrs)} />"]
    if active_workers_summary.strip():
        user_parts.append(f"<active_workers>\n{active_workers_summary.strip()}\n</active_workers>")
    if pending_overlay.strip():
        user_parts.append(pending_overlay.strip())
    user_parts.append("Someone is waiting.")
    user_parts.append(question.strip())

    return {
        "custom_prompt": custom_prompt,
        "sections": {"syke_memory": syke_memory_section},
        "user_message": "\n\n".join(user_parts),
    }
