"""Transactional post-commit action outbox for background Syke wakes.

Synthesis wakes remain strictly transactional on ``syke.db``: if a wake fails or
rolls back, staged files under ``workspace/outbox/*.json`` are cleared and NEVER
dispatched. Only after ``pi_synthesize`` commits cleanly does ``SykeDaemon`` call
``dispatch_wake_outbox(...)`` to execute bounded internal actions:

  - ``thread_post``: append a concise proactive update into an owner thread and
    push ``thread/sync_res`` to paired own devices (triggering Web Push when locked).
  - ``page_save``: pin a local HTML file to the owner's own-device encrypted saved pages
    (key-free ``#page=<id>`` only; external ``share``/``public`` forbidden).
  - ``spawn_worker``: kick off a depth-1 follow-up worker (local or ``on_peer``)
    whose result lands back in the thread on completion.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

WAKE_OUTBOX_DIRNAME = "outbox"
WAKE_UPDATES_THREAD_ID = "thr-wake-updates"
WAKE_UPDATES_THREAD_TITLE = "Syke updates"
MAX_WAKE_ACTIONS_PER_CYCLE = 3
MAX_ACTION_FILE_BYTES = 32 * 1024
MAX_THREAD_POST_CHARS = 8000
MAX_WORKER_TASK_CHARS = 4000
DEDUPE_WINDOW_S = 6 * 3600
_LEDGER_FILENAME = "wake-outbox-ledger.json"

ALLOWED_WAKE_ACTION_TYPES = frozenset({"thread_post", "page_save", "spawn_worker"})


def wake_outbox_dir(workspace_root: Path) -> Path:
    return workspace_root.expanduser().resolve() / WAKE_OUTBOX_DIRNAME


def clear_uncommitted_wake_outbox(workspace_root: Path) -> int:
    """Remove any staged outbox JSON files left behind by a failed or rejected wake."""
    outbox_dir = wake_outbox_dir(workspace_root)
    if not outbox_dir.is_dir():
        return 0
    removed = 0
    for entry in sorted(outbox_dir.iterdir()):
        if entry.is_symlink() or not entry.is_file() or entry.suffix.lower() != ".json":
            continue
        try:
            entry.unlink()
            removed += 1
        except OSError:
            pass
    return removed


def _ledger_path(control_dir: Path) -> Path:
    return control_dir.expanduser().resolve() / "runtime" / _LEDGER_FILENAME


def _load_dedupe_ledger(control_dir: Path, *, now: float) -> dict[str, float]:
    path = _ledger_path(control_dir)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    cutoff = now - DEDUPE_WINDOW_S
    return {
        str(k): float(v)
        for k, v in raw.items()
        if isinstance(k, str) and isinstance(v, (int, float)) and float(v) >= cutoff
    }


def _save_dedupe_ledger(control_dir: Path, ledger: dict[str, float]) -> None:
    path = _ledger_path(control_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(ledger, handle, sort_keys=True)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _action_fingerprint(action_type: str, item: dict[str, Any]) -> str:
    canonical = json.dumps(
        {
            "type": action_type,
            "thread_id": str(item.get("thread_id") or "").strip(),
            "text": " ".join(str(item.get("text") or "").split()),
            "path": str(item.get("path") or "").strip(),
            "title": str(item.get("title") or "").strip(),
            "task": " ".join(str(item.get("task") or "").split()),
            "on_peer": str(item.get("on_peer") or "").strip().lower(),
        },
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


def _own_device_peer_pubkeys(*, home: Path | None = None) -> list[str]:
    try:
        from syke.net.devices import active_peer_pubkeys, load_devices_state

        state = load_devices_state(home=home)
        if not str((state.get("this_device") or {}).get("cert_json") or ""):
            return []
        this_pk = str((state.get("this_device") or {}).get("pubkey") or "").lower()
        revoked = {str(p).lower() for p in (state.get("revoked") or {})}
        devices = state.get("devices") if isinstance(state.get("devices"), dict) else {}
        out: list[str] = []
        for pk in active_peer_pubkeys(state):
            pk_lc = str(pk).strip().lower()
            if not pk_lc or pk_lc == this_pk or pk_lc in revoked:
                continue
            info = devices.get(pk_lc) or devices.get(pk) or {}
            peer_kind = (
                str(info.get("peer_kind") or "own_device").strip().lower()
                if isinstance(info, dict)
                else "own_device"
            )
            if peer_kind == "own_device":
                out.append(pk_lc)
        return out
    except Exception:
        return []


def dispatch_wake_outbox(
    *,
    workspace_root: Path,
    control_dir: Path,
    machine_name: str,
    thread_manager: Any | None = None,
    worker_manager: Any | None = None,
    page_save_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    push_thread_fn: Callable[..., int] | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """Validate, deduplicate, and execute staged post-commit wake actions."""
    outbox_dir = wake_outbox_dir(workspace_root)
    report: dict[str, Any] = {
        "dispatched": 0,
        "skipped_duplicate": 0,
        "skipped_invalid": 0,
        "skipped_cap": 0,
        "errors": [],
        "actions": [],
    }
    if not outbox_dir.is_dir():
        return report

    files = sorted(
        (
            entry
            for entry in outbox_dir.iterdir()
            if not entry.is_symlink() and entry.is_file() and entry.suffix.lower() == ".json"
        ),
        key=lambda p: p.name,
    )
    if not files:
        return report

    now = time.time()
    ledger = _load_dedupe_ledger(control_dir, now=now)
    ledger_dirty = False

    from syke.spaces import load_spaces

    spaces_reg = load_spaces(home=home)

    for entry in files:
        try:
            raw_bytes = entry.read_bytes()
        except OSError:
            report["skipped_invalid"] += 1
            continue
        finally:
            try:
                entry.unlink()
            except OSError:
                pass

        if len(raw_bytes) > MAX_ACTION_FILE_BYTES:
            report["skipped_invalid"] += 1
            continue
        try:
            payload = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            report["skipped_invalid"] += 1
            continue
        if not isinstance(payload, dict):
            report["skipped_invalid"] += 1
            continue

        action_type = str(payload.get("type") or "").strip().lower()
        if action_type not in ALLOWED_WAKE_ACTION_TYPES:
            report["skipped_invalid"] += 1
            continue
        if payload.get("public") or payload.get("share") or payload.get("direct_key"):
            report["skipped_invalid"] += 1
            continue

        if report["dispatched"] >= MAX_WAKE_ACTIONS_PER_CYCLE:
            report["skipped_cap"] += 1
            continue

        fp = _action_fingerprint(action_type, payload)
        if fp in ledger:
            report["skipped_duplicate"] += 1
            continue

        try:
            if action_type == "thread_post":
                if thread_manager is None:
                    raise RuntimeError("ThreadManager unavailable")
                text = str(payload.get("text") or "").strip()
                if not text:
                    report["skipped_invalid"] += 1
                    continue
                if len(text) > MAX_THREAD_POST_CHARS:
                    text = text[: MAX_THREAD_POST_CHARS - 1].rstrip() + "…"
                target_tid = str(payload.get("thread_id") or "").strip() or WAKE_UPDATES_THREAD_ID
                title = str(payload.get("title") or "").strip()[:120] or (
                    WAKE_UPDATES_THREAD_TITLE if target_tid == WAKE_UPDATES_THREAD_ID else ""
                )
                notify = bool(payload.get("notify", True))

                existing_th = thread_manager.get_thread(target_tid)
                if existing_th is not None and spaces_reg.is_local_only_space(
                    existing_th.get("space_id")
                ):
                    raise PermissionError("Refusing remote wake thread_post on local_only Space")
                thread_manager.ensure_thread(target_tid, title=title, target_kind="local")

                if notify:
                    record_sub = getattr(thread_manager, "record_remote_subscriber", None)
                    if callable(record_sub):
                        for pk in _own_device_peer_pubkeys(home=home):
                            try:
                                record_sub(target_tid, pk)
                            except Exception:
                                pass

                msg = thread_manager.append_message(
                    target_tid,
                    role="assistant",
                    text=text,
                    status="completed",
                    status_message="Background wake update",
                    origin_device=machine_name,
                    target_machine=machine_name,
                    worker_meta={"source": "wake_outbox", "notify": notify},
                )
                if getattr(thread_manager, "event_bus", None) is not None:
                    thread_manager.event_bus.publish(
                        "thread_updated",
                        {
                            "thread_id": target_tid,
                            "thread": thread_manager.get_thread(target_tid),
                            "assistant_message": msg,
                        },
                    )
                    thread_manager.event_bus.publish(
                        "turn_done",
                        {
                            "thread_id": target_tid,
                            "msg_id": msg.get("id", ""),
                            "text": text,
                            "answer": text,
                            "status": "completed",
                            "message": msg,
                        },
                    )
                pushed = 0
                if notify and callable(push_thread_fn):
                    pushed = int(
                        push_thread_fn(target_tid, include_threads_list=True, notify=True) or 0
                    )
                report["actions"].append(
                    {"type": "thread_post", "thread_id": target_tid, "pushed_peers": pushed}
                )

            elif action_type == "page_save":
                if not callable(page_save_fn):
                    raise RuntimeError("page_save handler unavailable")
                raw_path = str(payload.get("path") or "").strip()
                if not raw_path:
                    report["skipped_invalid"] += 1
                    continue
                res = page_save_fn(
                    {
                        "path": raw_path,
                        "title": str(payload.get("title") or "").strip() or None,
                        "_restricted": True,
                    }
                )
                report["actions"].append(
                    {
                        "type": "page_save",
                        "page_id": str((res or {}).get("id") or ""),
                        "title": str((res or {}).get("title") or ""),
                    }
                )

            elif action_type == "spawn_worker":
                if worker_manager is None:
                    raise RuntimeError("WorkerManager unavailable")
                task = str(payload.get("task") or "").strip()
                if not task:
                    report["skipped_invalid"] += 1
                    continue
                if len(task) > MAX_WORKER_TASK_CHARS:
                    task = task[:MAX_WORKER_TASK_CHARS]
                on_peer = str(payload.get("on_peer") or "").strip() or None
                target_tid = str(payload.get("thread_id") or "").strip() or WAKE_UPDATES_THREAD_ID
                if thread_manager is not None:
                    existing_th = thread_manager.get_thread(target_tid)
                    if existing_th is not None and spaces_reg.is_local_only_space(
                        existing_th.get("space_id")
                    ):
                        raise PermissionError(
                            "Refusing wake spawn_worker on local_only Space thread"
                        )
                    thread_manager.ensure_thread(
                        target_tid,
                        title=WAKE_UPDATES_THREAD_TITLE
                        if target_tid == WAKE_UPDATES_THREAD_ID
                        else "",
                        target_kind="local",
                    )
                    record_sub = getattr(thread_manager, "record_remote_subscriber", None)
                    if callable(record_sub):
                        for pk in _own_device_peer_pubkeys(home=home):
                            try:
                                record_sub(target_tid, pk)
                            except Exception:
                                pass
                spawned = worker_manager.spawn(
                    task=task,
                    thread_id=target_tid,
                    on_peer=on_peer,
                    wait=False,
                    notify=bool(payload.get("notify", False)),
                    worker_depth=1,
                    hop_count=0,
                    remote_readonly=False,
                )
                report["actions"].append(
                    {
                        "type": "spawn_worker",
                        "worker_id": str((spawned or {}).get("worker_id") or ""),
                        "thread_id": target_tid,
                        "on_peer": on_peer,
                    }
                )

            ledger[fp] = now
            ledger_dirty = True
            report["dispatched"] += 1
        except Exception as exc:
            logger.warning("Wake outbox action %s failed: %s", entry.name, exc)
            report["errors"].append(f"{entry.name}: {exc}")

    if ledger_dirty:
        try:
            _save_dedupe_ledger(control_dir, ledger)
        except OSError:
            pass

    return report
