"""Local metadata stores under ~/.syke/network/ for pins, share audit logs, and public staging."""

from __future__ import annotations

import json
import os
import secrets
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]


def network_dir(*, home: Path | None = None) -> Path:
    base = (home or Path.home()).expanduser().resolve()
    d = base / ".syke" / "network"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    if sys.platform != "win32":
        os.chmod(d, 0o700)
    return d


def local_pages_dir(*, home: Path | None = None) -> Path:
    """Return ~/.syke/pages/local/ for strictly loopback-only Space page snapshots."""
    base = (home or Path.home()).expanduser().resolve()
    d = base / ".syke" / "pages" / "local"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    if sys.platform != "win32":
        os.chmod(d, 0o700)
    return d


def write_local_page_html(page_id: str, html: str, *, home: Path | None = None) -> Path:
    """Atomically persist bundled HTML for a local_only Space page (mode 0600)."""
    clean_id = str(page_id or "").strip()
    if not clean_id or clean_id in {".", ".."} or Path(clean_id).name != clean_id:
        raise ValueError(f"Invalid local page id: {page_id!r}")
    target_dir = local_pages_dir(home=home)
    target = target_dir / f"{clean_id}.html"
    tmp = target_dir / f".{clean_id}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    try:
        tmp.write_text(html, encoding="utf-8")
        if sys.platform != "win32":
            os.chmod(tmp, 0o600)
        tmp.replace(target)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return target


def _resolve_space_for_path(path: str | Path | None, *, home: Path | None = None):
    from syke.spaces import SPACES_PATH, resolve_space_for_path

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


def _enforce_local_only_pin_fields(
    record: dict[str, Any],
    *,
    existing_pins: list[dict[str, Any]],
    space_id: str | None = None,
    local_only: bool = False,
    home: Path | None = None,
) -> dict[str, Any]:
    """Apply Space metadata and the monotonic local_only invariant to a pin record."""
    entry = dict(record)
    rec_src = str(entry.get("source_path") or "").strip()
    matched_space = _resolve_space_for_path(rec_src, home=home) if rec_src else None

    was_local_only = any(bool(p.get("local_only")) for p in existing_pins)
    effective_local_only = (
        bool(entry.get("local_only", False))
        or bool(local_only)
        or was_local_only
        or bool(matched_space and matched_space.local_only)
    )

    clean_kw_space = (
        space_id.strip().lower() if isinstance(space_id, str) and space_id.strip() else None
    )
    clean_rec_space = str(entry.get("space_id") or "").strip().lower() or None
    prev_space = next(
        (str(p.get("space_id") or "").strip().lower() for p in existing_pins if p.get("space_id")),
        None,
    )
    effective_space_id = (
        clean_kw_space
        or clean_rec_space
        or (matched_space.id if matched_space is not None else None)
        or prev_space
    )
    if effective_space_id:
        entry["space_id"] = effective_space_id

    if effective_local_only:
        entry["local_only"] = True
        pid = str(entry.get("id") or str(entry.get("sha256") or "")[:12]).strip()
        raw_viewer = str(entry.get("viewer_url") or "").strip()
        if not raw_viewer or (
            raw_viewer.startswith(("http://", "https://"))
            and not raw_viewer.startswith(("http://127.0.0.1", "http://localhost"))
        ):
            entry["viewer_url"] = f"#page={pid}" if pid else ""
        entry.pop("relay_url", None)
        entry.pop("key_b64url", None)
        if not entry.get("local_html_path"):
            prev_local_html = next(
                (
                    str(p.get("local_html_path") or "").strip()
                    for p in existing_pins
                    if p.get("local_html_path")
                ),
                "",
            )
            if prev_local_html:
                entry["local_html_path"] = prev_local_html
    else:
        entry["local_only"] = False

    return entry


def _atomic_write_json(path: Path, data: Any, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    try:
        tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        if sys.platform != "win32":
            os.chmod(tmp, mode)
        tmp.replace(path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


@contextmanager
def _pins_lock(*, home: Path | None = None) -> Iterator[None]:
    lock_path = network_dir(home=home) / "pins.json.lock"
    fh = lock_path.open("a+", encoding="utf-8")
    try:
        if sys.platform != "win32":
            os.chmod(lock_path, 0o600)
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


def _load_pins_unlocked(*, home: Path | None = None) -> list[dict[str, Any]]:
    path = network_dir(home=home) / "pins.json"
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def load_pins(*, home: Path | None = None) -> list[dict[str, Any]]:
    return _load_pins_unlocked(home=home)


def upsert_pin(
    record: dict[str, Any],
    *,
    home: Path | None = None,
    space_id: str | None = None,
    local_only: bool = False,
) -> dict[str, Any]:
    with _pins_lock(home=home):
        pins = _load_pins_unlocked(home=home)
        rec_id = str(record.get("id") or "").strip()
        rec_src = str(record.get("source_path") or "").strip()
        matched: list[dict[str, Any]] = []
        kept: list[dict[str, Any]] = []
        for p in pins:
            same_src = bool(rec_src and str(p.get("source_path") or "").strip() == rec_src)
            same_id = bool(rec_id and str(p.get("id") or "").strip() == rec_id)
            if same_src or same_id:
                matched.append(p)
            else:
                kept.append(p)
        entry = _enforce_local_only_pin_fields(
            record,
            existing_pins=matched,
            space_id=space_id,
            local_only=local_only,
            home=home,
        )
        kept.insert(0, entry)
        _atomic_write_json(network_dir(home=home) / "pins.json", kept, mode=0o600)
    return entry


def update_pin_if_unchanged(
    page_id: str,
    expected_rev: int,
    new_record: dict[str, Any],
    *,
    home: Path | None = None,
) -> bool:
    """Atomically commit a background refresh only if the pin still exists at expected_rev."""
    with _pins_lock(home=home):
        pins = _load_pins_unlocked(home=home)
        idx = next((i for i, p in enumerate(pins) if p.get("id") == page_id), None)
        if idx is None:
            return False
        cur_rev = int(pins[idx].get("page_rev") or 0)
        if cur_rev != expected_rev:
            return False
        prev_pin = pins.pop(idx)
        entry = _enforce_local_only_pin_fields(
            new_record,
            existing_pins=[prev_pin],
            home=home,
        )
        pins.insert(0, entry)
        _atomic_write_json(network_dir(home=home) / "pins.json", pins, mode=0o600)
        return True


def migrate_local_only_pins(home: Path | None = None) -> int:
    """Scan pins.json and enforce monotonic local_only isolation for pins in local_only Spaces."""
    with _pins_lock(home=home):
        pins = _load_pins_unlocked(home=home)
        if not pins:
            return 0
        updated = 0
        new_pins: list[dict[str, Any]] = []
        for pin in pins:
            if not isinstance(pin, dict):
                new_pins.append(pin)
                continue
            src = str(pin.get("source_path") or "").strip()
            sp = _resolve_space_for_path(src, home=home) if src else None
            if sp is not None and sp.local_only:
                pid = str(pin.get("id") or str(pin.get("sha256") or "")[:12]).strip()
                desired_viewer = f"#page={pid}" if pid else ""
                needs_update = (
                    pin.get("local_only") is not True
                    or pin.get("space_id") != sp.id
                    or "relay_url" in pin
                    or "key_b64url" in pin
                    or str(pin.get("viewer_url") or "") != desired_viewer
                )
                if needs_update:
                    migrated = dict(pin)
                    migrated["local_only"] = True
                    migrated["space_id"] = sp.id
                    migrated["viewer_url"] = desired_viewer
                    migrated.pop("relay_url", None)
                    migrated.pop("key_b64url", None)
                    new_pins.append(migrated)
                    updated += 1
                    continue
            new_pins.append(pin)
        if updated > 0:
            _atomic_write_json(network_dir(home=home) / "pins.json", new_pins, mode=0o600)
        return updated


def remove_pin(pin_id_or_sha: str, *, home: Path | None = None) -> dict[str, Any] | None:
    target = (pin_id_or_sha or "").strip()
    if not target:
        return None
    with _pins_lock(home=home):
        pins = _load_pins_unlocked(home=home)
        removed: dict[str, Any] | None = None
        kept: list[dict[str, Any]] = []
        for p in pins:
            if removed is None and (
                p.get("id") == target or str(p.get("sha256", "")).startswith(target)
            ):
                removed = p
            else:
                kept.append(p)
        if removed is not None:
            _atomic_write_json(network_dir(home=home) / "pins.json", kept, mode=0o600)
            raw_local = str(removed.get("local_html_path") or "").strip()
            if raw_local:
                try:
                    local_root = (
                        (home or Path.home()).expanduser().resolve() / ".syke" / "pages" / "local"
                    )
                    candidate = Path(raw_local).expanduser().resolve()
                    if candidate.is_relative_to(local_root) and candidate.is_file():
                        candidate.unlink(missing_ok=True)
                except OSError:
                    pass
        return removed


def append_share_audit(entry: dict[str, Any], *, home: Path | None = None) -> None:
    """Append a non-secret audit record to ~/.syke/network/shares.jsonl (never logs #k= keys)."""
    safe_entry = {
        k: v
        for k, v in entry.items()
        if k not in {"key", "key_b64", "key_b64url", "secret", "owner_secret_hex"}
    }
    path = network_dir(home=home) / "shares.jsonl"
    line = json.dumps(safe_entry, sort_keys=True) + "\n"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)
    if sys.platform != "win32":
        os.chmod(path, 0o600)


def stage_public_share(
    *,
    source_path: str,
    slug: str,
    title: str,
    sha256: str,
    bundled_bytes: int,
    relay_url: str,
    home: Path | None = None,
) -> dict[str, Any]:
    """Stage a pending --public share for out-of-band human approval outside agent PTYs."""
    path = network_dir(home=home) / "pending_public.json"
    items: list[dict[str, Any]] = []
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                now = int(time.time())
                items = [x for x in raw if int(x.get("expires_at", 0)) > now]
        except (OSError, json.JSONDecodeError):
            items = []

    token = secrets.token_hex(4)
    now = int(time.time())
    entry = {
        "token": token,
        "source_path": source_path,
        "slug": slug,
        "title": title,
        "sha256": sha256,
        "bundled_bytes": bundled_bytes,
        "relay_url": relay_url,
        "created_at": now,
        "expires_at": now + 600,
    }
    items.append(entry)
    _atomic_write_json(path, items, mode=0o600)
    return entry


def pop_pending_public_share(token: str, *, home: Path | None = None) -> dict[str, Any] | None:
    path = network_dir(home=home) / "pending_public.json"
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, list):
        return None
    now = int(time.time())
    matched: dict[str, Any] | None = None
    kept: list[dict[str, Any]] = []
    for item in raw:
        if int(item.get("expires_at", 0)) <= now:
            continue
        if matched is None and item.get("token") == token:
            matched = item
        else:
            kept.append(item)
    _atomic_write_json(path, kept, mode=0o600)
    return matched
