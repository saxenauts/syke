"""Provider-agnostic monthly spend cap projected from native Pi JSONL sessions.

Enforces an optional monthly USD limit across ALL configured LLM providers
combined (Google, Anthropic, OpenAI, OpenCode, custom endpoints, etc.) without
maintaining a second ledger.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from syke import config as syke_config
from syke.time import resolve_user_tz

_BUDGET_ALERTS_FILENAME = "budget-alerts.json"
_PROVIDER_ALERT_PREFIX = "provider|"


def _parse_iso_utc(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _month_window(
    now_utc: datetime,
    period_start_raw: str = "",
) -> tuple[datetime, str]:
    """Return (window_start_utc, month_label) in the user's timezone."""
    tz = resolve_user_tz()
    local_now = now_utc.astimezone(tz)
    month_label = local_now.strftime("%Y-%m")
    month_start_local = local_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    month_start_utc = month_start_local.astimezone(UTC)

    override = _parse_iso_utc(period_start_raw)
    if override is not None and month_start_utc < override <= now_utc:
        return override, month_label
    return month_start_utc, month_label


def _operation_kind(name: str | None) -> str:
    if not isinstance(name, str) or not name:
        return "session"
    for prefix, kind in (
        ("syke:ask:", "ask"),
        ("syke:thread:", "ask"),
        ("syke:synthesis:", "synthesis"),
        ("syke:worker:", "worker"),
    ):
        if name.startswith(prefix) and name.removeprefix(prefix):
            return kind
    return "session"


def _budget_override_active() -> bool:
    return os.getenv("SYKE_IGNORE_BUDGET", "").strip().lower() in {"1", "true", "yes"}


def monthly_spend_status(
    session_dir: str | Path | None = None,
    *,
    now: datetime | None = None,
    cap_usd: float | None = None,
    period_start: str | None = None,
) -> dict[str, Any]:
    """Compute provider-agnostic month-to-date spend from native Pi JSONL sessions."""
    from syke.runtime import workspace as workspace_module

    now_utc = (
        datetime.now(UTC)
        if now is None
        else (now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC))
    )
    resolved_cap = (
        float(cap_usd)
        if cap_usd is not None
        else float(getattr(syke_config, "MONTHLY_BUDGET_USD", 0.0) or 0.0)
    )
    resolved_period_start = (
        period_start
        if period_start is not None
        else str(getattr(syke_config, "BUDGET_PERIOD_START", "") or "")
    )
    window_start_utc, month_label = _month_window(now_utc, resolved_period_start)

    root = Path(session_dir or workspace_module.SESSIONS_DIR).expanduser().resolve()
    spent_usd = 0.0
    by_provider: dict[str, float] = {}
    by_operation: dict[str, float] = {}
    sessions_counted = 0
    turns_counted = 0

    if root.is_dir():
        window_start_ts = window_start_utc.timestamp()
        for path in root.glob("*.jsonl"):
            try:
                st = path.stat()
            except OSError:
                continue
            # Fast skip: if the file has not been modified since the window started,
            # no assistant message inside can fall inside [window_start_utc, now_utc].
            if st.st_mtime < window_start_ts - 1.0:
                continue

            session_kind = "session"
            session_provider = "unknown"
            session_started: datetime | None = None
            session_cost_in_window = 0.0
            session_turns_in_window = 0

            try:
                with path.open(encoding="utf-8") as handle:
                    for line in handle:
                        try:
                            entry = json.loads(line)
                        except (json.JSONDecodeError, TypeError):
                            continue
                        if not isinstance(entry, dict):
                            continue
                        entry_ts = _parse_iso_utc(entry.get("timestamp"))
                        if entry_ts is not None and session_started is None:
                            session_started = entry_ts

                        etype = entry.get("type")
                        if etype == "session_info":
                            raw_name = entry.get("name")
                            if isinstance(raw_name, str) and raw_name:
                                session_kind = _operation_kind(raw_name)
                            continue
                        if etype == "model_change":
                            raw_prov = entry.get("provider")
                            if isinstance(raw_prov, str) and raw_prov.strip():
                                session_provider = raw_prov.strip()
                            continue
                        if etype != "message":
                            continue

                        msg = entry.get("message")
                        if not isinstance(msg, dict) or msg.get("role") != "assistant":
                            continue

                        raw_prov = msg.get("provider")
                        prov = (
                            raw_prov.strip()
                            if isinstance(raw_prov, str) and raw_prov.strip()
                            else session_provider
                        )
                        ts = entry_ts or session_started
                        if ts is None or ts < window_start_utc or ts > now_utc:
                            continue

                        usage = msg.get("usage")
                        cost_val = 0.0
                        if isinstance(usage, dict):
                            cost_obj = usage.get("cost")
                            if isinstance(cost_obj, dict):
                                try:
                                    cost_val = max(0.0, float(cost_obj.get("total") or 0.0))
                                except (TypeError, ValueError):
                                    cost_val = 0.0

                        session_turns_in_window += 1
                        if cost_val > 0.0:
                            session_cost_in_window += cost_val
                            by_provider[prov] = by_provider.get(prov, 0.0) + cost_val
            except OSError:
                continue

            if session_turns_in_window > 0:
                sessions_counted += 1
                turns_counted += session_turns_in_window
            if session_cost_in_window > 0.0:
                spent_usd += session_cost_in_window
                by_operation[session_kind] = (
                    by_operation.get(session_kind, 0.0) + session_cost_in_window
                )

    enabled = resolved_cap > 0.0
    ignored = _budget_override_active()
    enforced = enabled and not ignored
    exceeded = enabled and spent_usd >= resolved_cap
    warning_80 = enabled and spent_usd >= (resolved_cap * 0.8)
    remaining_usd = max(0.0, resolved_cap - spent_usd) if enabled else None
    pct_used = round((spent_usd / resolved_cap) * 100.0, 1) if enabled else None

    return {
        "enabled": enabled,
        "enforced": enforced,
        "ignored": ignored,
        "month": month_label,
        "window_start": window_start_utc.isoformat(),
        "cap_usd": round(resolved_cap, 2),
        "spent_usd": round(spent_usd, 4),
        "remaining_usd": round(remaining_usd, 4) if remaining_usd is not None else None,
        "pct_used": pct_used,
        "warning_80": warning_80,
        "exceeded": exceeded,
        "sessions_counted": sessions_counted,
        "turns_counted": turns_counted,
        "by_provider": {
            k: round(v, 4) for k, v in sorted(by_provider.items(), key=lambda item: -item[1])
        },
        "by_operation": {
            k: round(v, 4) for k, v in sorted(by_operation.items(), key=lambda item: -item[1])
        },
    }


def _provider_breakdown_text(by_provider: dict[str, Any]) -> str:
    if not isinstance(by_provider, dict) or not by_provider:
        return "no provider breakdown yet"
    parts = [f"{prov} ${float(amt):.2f}" for prov, amt in list(by_provider.items())[:5]]
    return ", ".join(parts)


def budget_exceeded_message(status: dict[str, Any]) -> str:
    spent = float(status.get("spent_usd") or 0.0)
    cap = float(status.get("cap_usd") or 0.0)
    breakdown = _provider_breakdown_text(status.get("by_provider") or {})
    return (
        f"Monthly spend cap reached (${spent:.2f} / ${cap:.2f} across all providers: {breakdown}). "
        f"Raise it with `syke setup config set budget.monthly_usd <amount>` (or 0 to disable), "
        f"or set SYKE_IGNORE_BUDGET=1 for a one-off override."
    )


def _alerts_path(control_dir: Path) -> Path:
    return control_dir / "runtime" / _BUDGET_ALERTS_FILENAME


def _load_sent_alerts(control_dir: Path) -> dict[str, str]:
    path = _alerts_path(control_dir)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {str(k): str(v) for k, v in raw.items()}
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def _save_sent_alerts(control_dir: Path, data: dict[str, str]) -> None:
    path = _alerts_path(control_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=path.parent, prefix=".budget-alerts-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _post_wake_alert(
    *,
    dedupe_key: str,
    body: str,
    status_message: str,
    worker_meta: dict[str, Any],
    control_dir: Path,
    machine_name: str,
    thread_manager: Any | None = None,
    push_thread_fn: Any | None = None,
    home: Path | None = None,
) -> bool:
    """Post a single deduped host alert into ``Syke updates`` and wake paired phones."""
    sent = _load_sent_alerts(control_dir)
    if dedupe_key in sent:
        return False

    if thread_manager is not None:
        from syke.runtime.wake_outbox import (
            WAKE_UPDATES_THREAD_ID,
            WAKE_UPDATES_THREAD_TITLE,
            _own_device_peer_pubkeys,
        )

        thread_manager.ensure_thread(
            WAKE_UPDATES_THREAD_ID,
            title=WAKE_UPDATES_THREAD_TITLE,
            target_kind="local",
        )
        record_sub = getattr(thread_manager, "record_remote_subscriber", None)
        if callable(record_sub):
            for pk in _own_device_peer_pubkeys(home=home):
                try:
                    record_sub(WAKE_UPDATES_THREAD_ID, pk)
                except Exception:
                    pass
        msg = thread_manager.append_message(
            WAKE_UPDATES_THREAD_ID,
            role="assistant",
            text=body,
            status="completed",
            status_message=status_message,
            origin_device=machine_name,
            target_machine=machine_name,
            worker_meta=worker_meta,
        )
        event_bus = getattr(thread_manager, "event_bus", None)
        if event_bus is not None:
            try:
                event_bus.publish(
                    "thread_updated",
                    {
                        "thread_id": WAKE_UPDATES_THREAD_ID,
                        "thread": thread_manager.get_thread(WAKE_UPDATES_THREAD_ID),
                        "assistant_message": msg,
                    },
                )
            except Exception:
                pass
        if callable(push_thread_fn):
            try:
                push_thread_fn(WAKE_UPDATES_THREAD_ID, include_threads_list=True, notify=True)
            except TypeError:
                push_thread_fn(WAKE_UPDATES_THREAD_ID)

    sent[dedupe_key] = datetime.now(UTC).isoformat()
    if len(sent) > 64:
        for old_key in sorted(sent, key=lambda k: sent[k])[:-64]:
            sent.pop(old_key, None)
    _save_sent_alerts(control_dir, sent)
    return True


def maybe_emit_budget_alert(
    *,
    status: dict[str, Any],
    control_dir: Path,
    machine_name: str,
    thread_manager: Any | None = None,
    push_thread_fn: Any | None = None,
) -> str | None:
    """Emit a single factual alert when the host actually pauses runs at 100% cap."""
    if not status.get("enabled") or not status.get("exceeded"):
        return None
    level = "100pct"
    spent = float(status.get("spent_usd") or 0.0)
    cap = float(status.get("cap_usd") or 0.0)
    breakdown = _provider_breakdown_text(status.get("by_provider") or {})
    posted = _post_wake_alert(
        dedupe_key=f"{status.get('month')}|{status.get('window_start')}|{status.get('cap_usd')}|{level}",
        body=(
            f"Monthly spend cap reached on {machine_name}: ${spent:.2f} / ${cap:.2f} across all "
            f"providers ({breakdown}). Background wakes and new asks are paused until next month "
            f"or until you raise budget.monthly_usd."
        ),
        status_message="Monthly spend alert",
        worker_meta={"source": "budget_alert", "level": level},
        control_dir=control_dir,
        machine_name=machine_name,
        thread_manager=thread_manager,
        push_thread_fn=push_thread_fn,
    )
    return level if posted else None


def clear_provider_outage_alerts(control_dir: Path) -> bool:
    """Clear deduped provider billing/auth outage entries after a clean wake."""
    sent = _load_sent_alerts(control_dir)
    kept = {k: v for k, v in sent.items() if not k.startswith(_PROVIDER_ALERT_PREFIX)}
    if len(kept) == len(sent):
        return False
    _save_sent_alerts(control_dir, kept)
    return True


def maybe_emit_provider_outage_alert(
    *,
    error: str | None,
    control_dir: Path,
    machine_name: str,
    provider: str | None = None,
    model: str | None = None,
    thread_manager: Any | None = None,
    push_thread_fn: Any | None = None,
    home: Path | None = None,
) -> str | None:
    """Emit ONE deduped alert when synthesis fails with a fatal billing/auth error."""
    from syke.llm.pi_client import classify_provider_error

    category = classify_provider_error(error)
    if category not in {"billing", "auth"}:
        return None

    norm_provider = str(provider or "").strip().lower() or "default"
    label = (
        f"{norm_provider}/{model}"
        if norm_provider != "default" and model
        else (norm_provider if norm_provider != "default" else str(model or ""))
    )
    clean_error = " ".join(str(error or "").split()).strip()[:220]
    target_desc = f" ({label})" if label else ""
    kind_desc = "billing/credits" if category == "billing" else "authentication"
    action = (
        "Top up credits or switch provider/model"
        if category == "billing"
        else "Refresh credentials or update your API key"
    )
    posted = _post_wake_alert(
        dedupe_key=f"{_PROVIDER_ALERT_PREFIX}{category}|{norm_provider}",
        body=(
            f"Syke wakes failing on {machine_name}: provider {kind_desc} error"
            f"{target_desc} — {clean_error}. {action}; wakes will recover automatically."
        ),
        status_message=f"Provider {category} alert",
        worker_meta={
            "source": "provider_outage_alert",
            "category": category,
            "provider": norm_provider,
        },
        control_dir=control_dir,
        machine_name=machine_name,
        thread_manager=thread_manager,
        push_thread_fn=push_thread_fn,
        home=home,
    )
    return category if posted else None
