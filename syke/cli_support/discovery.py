"""<50ms offline Agent Orientation Card, runtime --schema introspection, and --search discovery.

Intentionally imports ONLY Python stdlib + Click so `syke --json`, `syke --schema`, and
`syke --search` execute in ~15-40ms with zero Rust/crypto/network/Rich startup overhead.
"""

from __future__ import annotations

import json
import os
import platform
import re
import secrets
import socket
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

import click

from syke import __version__
from syke.cli_support.exit_codes import EXIT_CODE_DOCS

AWAKE_WINDOW_S = 900  # <= 15m considered recently awake
RECENT_WINDOW_S = 3600  # <= 1h considered recent
_NON_ASKABLE_NAME_RE = re.compile(r"^(?:browser|iphone|ipad|android|phone)(?:\s+\d+)?$")
_SPACE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_WORD_RE = re.compile(r"[a-z0-9_-]+")


def _home_path(home: Path | None = None) -> Path:
    return (home or Path.home()).expanduser().resolve()


def _is_file_safe(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _exists_safe(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def _is_network_dir_denied(root: Path) -> bool:
    """Return True when running inside a sandbox or ~/.syke/network is unreadable."""
    if os.environ.get("SYKE_DAEMON_RO_SOCKET") or os.environ.get("SYKE_TOOL_SANDBOX_PROFILE"):
        return True
    net_dir = root / ".syke" / "network"
    try:
        if net_dir.exists():
            os.listdir(net_dir)
    except PermissionError:
        return True
    except OSError:
        return False
    return False


def _ipc_catch_types() -> tuple[type[BaseException], ...]:
    """Return daemon IPC exception types, adding DaemonIpcRemoteError when the module has it."""
    try:
        import syke.daemon.ipc as daemon_ipc_mod
    except ImportError:
        return (OSError,)
    types: list[type[BaseException]] = [
        daemon_ipc_mod.DaemonIpcUnavailable,
        daemon_ipc_mod.DaemonIpcProtocolError,
        OSError,
    ]
    remote_cls = getattr(daemon_ipc_mod, "DaemonIpcRemoteError", None)
    if isinstance(remote_cls, type) and issubclass(remote_cls, BaseException):
        types.append(remote_cls)
    return tuple(types)


def _fetch_daemon_status_snapshot(user_id: str) -> dict[str, Any] | None:
    """Lazily query daemon_status_snapshot(user_id) over IPC when sandboxed."""
    try:
        from syke.daemon.ipc import daemon_status_snapshot
    except ImportError:
        return None
    try:
        snap = daemon_status_snapshot(user_id)
    except _ipc_catch_types():
        return None
    return snap if isinstance(snap, dict) else None


def _read_json_safe(path: Path, default: Any) -> Any:
    if not _is_file_safe(path):
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def _macos_filesystem_access_health_status(root: Path) -> dict[str, Any]:
    """Evaluate macOS protected-folder access consistently with `syke trust doctor`.

    Uses ``macos_filesystem_access_status()`` so stale records (e.g. old probe
    timeouts with ``runtime_identity: null`` or changed runtime binaries) are
    classified as ``"stale"`` rather than false-red ``"blocked"``.
    """
    fs_path = root / ".syke" / "control" / "filesystem-access.json"
    raw_state = _read_json_safe(fs_path, {})
    if not isinstance(raw_state, dict) or not raw_state:
        return {"status": "not_checked"}
    if raw_state.get("status") != "blocked":
        return raw_state
    # Preserve minimal synthetic fixtures that omit schema_version/runtime_identity.
    if "runtime_identity" not in raw_state and "schema_version" not in raw_state:
        return raw_state
    try:
        from syke.runtime import macos_filesystem_access as mfa

        if fs_path.resolve() == mfa.ACCESS_STATE_PATH.resolve():
            return mfa.macos_filesystem_access_status()
        try:
            identity_matches = mfa._runtime_identities_match(
                raw_state.get("runtime_identity"),
                mfa._current_runtime_identity(),
            )
        except (OSError, RuntimeError):
            identity_matches = False
        folders = raw_state.get("folders")
        folder_payload = folders if isinstance(folders, dict) else {}
        folders_ok, _ = mfa._folder_summary(folder_payload)
        ok = folders_ok and identity_matches
        return {
            **raw_state,
            "applicable": True,
            "ok": ok,
            "status": "granted" if ok else "stale" if not identity_matches else "blocked",
            "identity_matches": identity_matches,
            "detail": mfa._detail_for_state(raw_state, identity_matches=identity_matches),
        }
    except Exception:
        if raw_state.get("runtime_identity") is None:
            return {**raw_state, "status": "stale", "ok": False}
        return raw_state


def _classify_liveness(last_seen_at: int, now: int) -> str:
    if last_seen_at <= 0:
        return "unknown"
    age = max(0, now - last_seen_at)
    if age <= AWAKE_WINDOW_S:
        return "awake"
    if age <= RECENT_WINDOW_S:
        return "recent"
    return "asleep"


def _pid_is_alive(raw_pid: int) -> bool:
    """Return True if process ``raw_pid`` is alive without using POSIX-only os.kill on Windows."""
    if raw_pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            import ctypes

            process_query_limited_info = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(process_query_limited_info, False, raw_pid)
            if handle:
                ctypes.windll.kernel32.CloseHandle(handle)
                return True
        except Exception:
            return False
        return False
    try:
        os.kill(raw_pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _fast_daemon_probe(user_id: str, home: Path) -> dict[str, Any]:
    """<3ms check of daemon pidfile and UDS reachability (no subprocess/launchctl calls)."""
    pidfile = home / ".config" / "syke" / "daemon.pid"
    running = False
    pid: int | None = None
    if _is_file_safe(pidfile):
        try:
            raw_pid = int(pidfile.read_text(encoding="utf-8").strip())
            if _pid_is_alive(raw_pid):
                running = True
                pid = raw_pid
        except (ValueError, OSError):
            pass

    ro_sock = os.environ.get("SYKE_DAEMON_RO_SOCKET", "").strip()
    if ro_sock:
        sock_path = Path(ro_sock)
    else:
        try:
            from syke.daemon.ipc import socket_path_for_user

            sock_path = socket_path_for_user(user_id)
        except ImportError:
            safe_user = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in user_id)
            safe_user = safe_user.strip("_") or "default"
            sock_path = home / ".config" / "syke" / f"daemon-{safe_user}.sock"
    ipc_ok = False
    if hasattr(socket, "AF_UNIX") and _exists_safe(sock_path):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(0.08)
                s.connect(str(sock_path))
            ipc_ok = True
        except OSError:
            pass

    return {
        "running": running or ipc_ok,
        "pid": pid,
        "ipc_reachable": ipc_ok,
        "socket_path": str(sock_path),
    }


def _fast_local_web_url() -> str | None:
    """Return http://127.0.0.1:<port> when local web UI is enabled (stdlib-only <1ms)."""
    env_enabled = os.environ.get("SYKE_WEB_ENABLED")
    if env_enabled is not None:
        if env_enabled in {"0", "false", "False"}:
            return None
    else:
        cfg_mod = sys.modules.get("syke.config")
        if cfg_mod is not None and not bool(getattr(cfg_mod, "WEB_ENABLED", True)):
            return None

    raw_port = os.environ.get("SYKE_WEB_PORT", "").strip()
    if raw_port:
        try:
            port = int(raw_port)
        except ValueError:
            port = 8765
    else:
        cfg_mod = sys.modules.get("syke.config")
        port = int(getattr(cfg_mod, "WEB_PORT", 8765)) if cfg_mod is not None else 8765
    return f"http://127.0.0.1:{port}"


def _fast_provider_probe(home: Path) -> dict[str, Any]:
    """<2ms check of Pi settings.json for active provider/model without importing LLM stack."""
    pi_dir = Path(os.environ.get("SYKE_PI_AGENT_DIR") or (home / ".syke" / "pi-agent"))
    settings = _read_json_safe(pi_dir / "settings.json", {})
    if not isinstance(settings, dict):
        settings = {}
    provider = settings.get("defaultProvider")
    model = settings.get("defaultModel")
    env_provider = os.environ.get("SYKE_PROVIDER", "").strip()
    active_provider = env_provider or (str(provider) if provider else None)
    return {
        "configured": bool(active_provider),
        "id": active_provider,
        "model": str(model) if model else None,
    }


def _fast_memex_probe(home: Path, now: int) -> dict[str, Any]:
    memex_path = home / ".syke" / "workspace" / "MEMEX.md"
    if not _is_file_safe(memex_path):
        return {"present": False, "path": str(memex_path), "lines": 0, "age_s": None}
    try:
        st = memex_path.stat()
        text = memex_path.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        empty_placeholder = not text.strip() or text.lstrip().startswith(("[First run", "[No "))
        return {
            "present": not empty_placeholder,
            "path": str(memex_path),
            "lines": len(lines),
            "bytes": int(st.st_size),
            "age_s": max(0, int(now - st.st_mtime)),
        }
    except OSError:
        return {"present": False, "path": str(memex_path), "lines": 0, "age_s": None}


def _fast_peer_state_probe(
    home: Path, now: int
) -> tuple[dict[str, dict[str, Any]], dict[str, int]]:
    """Read peer_cards and note counts directly from peer_state.sqlite in read-only mode."""
    db_path = home / ".syke" / "network" / "peer_state.sqlite"
    cards_by_pk: dict[str, dict[str, Any]] = {}
    notes_count_by_pk: dict[str, int] = {}
    if not _is_file_safe(db_path):
        return cards_by_pk, notes_count_by_pk
    try:
        conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=0.5)
        conn.row_factory = sqlite3.Row
        try:
            for r in conn.execute("SELECT * FROM peer_cards").fetchall():
                pk = str(r["peer_pubkey"]).lower()
                caps: dict[str, Any] = {}
                try:
                    caps = json.loads(r["capabilities_json"] or "{}")
                except json.JSONDecodeError:
                    pass
                cards_by_pk[pk] = {
                    "peer_name": str(r["peer_name"]),
                    "os_name": str(r["os_name"]),
                    "origin_seq": int(r["origin_seq"] or 0),
                    "last_seen_at": int(r["last_seen_at"] or 0),
                    "capabilities": caps if isinstance(caps, dict) else {},
                }
            for r in conn.execute(
                "SELECT peer_pubkey, COUNT(*) AS cnt FROM peer_notes "
                "WHERE expires_at = 0 OR expires_at > ? GROUP BY peer_pubkey",
                (now,),
            ).fetchall():
                notes_count_by_pk[str(r["peer_pubkey"]).lower()] = int(r["cnt"])
        finally:
            conn.close()
    except sqlite3.Error:
        pass
    return cards_by_pk, notes_count_by_pk


def _fast_outbox_and_pages_probe(home: Path, now: int) -> dict[str, Any]:
    pins_raw = _read_json_safe(home / ".syke" / "network" / "pins.json", [])
    local_pins = [
        p
        for p in (pins_raw if isinstance(pins_raw, list) else [])
        if isinstance(p, dict) and (not p.get("expires_at") or int(p["expires_at"]) > now)
    ]
    local_shas = {str(p.get("sha256") or "").lower() for p in local_pins if p.get("sha256")}

    outbox_pending = 0
    dead_letter = 0
    synced_only = 0
    pending_jobs = 0
    last_sync_ts = 0

    db_path = home / ".syke" / "network" / "outbox.sqlite"
    if _is_file_safe(db_path):
        try:
            conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=0.5)
            conn.row_factory = sqlite3.Row
            try:
                cols = {
                    str(r["name"]) for r in conn.execute("PRAGMA table_info(outbox)").fetchall()
                }
                if "status" in cols:
                    outbox_pending = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM outbox WHERE status = 'pending'"
                        ).fetchone()[0]
                    )
                    dead_letter = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM outbox WHERE status = 'dead_letter'"
                        ).fetchone()[0]
                    )
                else:
                    outbox_pending = int(conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0])

                for r in conn.execute(
                    "SELECT sha256 FROM synced_cards WHERE expires_at = 0 OR expires_at > ?",
                    (now,),
                ).fetchall():
                    sha = str(r["sha256"] or "").lower()
                    if sha and sha not in local_shas:
                        synced_only += 1

                tables = {
                    str(r[0])
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                if "remote_jobs" in tables:
                    pending_jobs = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM remote_jobs "
                            "WHERE status IN ('queued', 'claimed', 'working')"
                        ).fetchone()[0]
                    )
                meta_row = conn.execute(
                    "SELECT value FROM sync_meta WHERE key = 'last_sync_ts'"
                ).fetchone()
                if meta_row and str(meta_row["value"]).isdigit():
                    last_sync_ts = int(meta_row["value"])
            finally:
                conn.close()
        except sqlite3.Error:
            pass

    return {
        "local_saved": len(local_pins),
        "peer_synced_extra": synced_only,
        "total_pages": len(local_pins) + synced_only,
        "outbox_pending": outbox_pending,
        "dead_letter_outbox": dead_letter,
        "pending_remote_jobs": pending_jobs,
        "last_sync_ts": last_sync_ts,
    }


def _safe_peer_md_name(name: str, pk: str) -> str:
    cleaned = (
        "".join(ch if (ch.isalnum() or ch in "._-") else "-" for ch in name.strip())
        .strip("-.")
        .lower()
    )
    return (cleaned or f"peer-{pk[:8]}")[:48] + ".md"


def _write_orientation_cache(home: Path, payload: dict[str, Any]) -> None:
    """Persist atomic ~/.syke/state/orientation.json (0600) best-effort without slowing CLI."""
    try:
        state_dir = home / ".syke" / "state"
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = state_dir / "orientation.json"
        tmp = state_dir / f".orientation.{os.getpid()}.{secrets.token_hex(3)}.tmp"
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        if sys.platform != "win32":
            os.chmod(tmp, 0o600)
        tmp.replace(target)
    except OSError:
        pass


def _fast_spaces_probe(home: Path) -> list[dict[str, Any]]:
    """<1ms stdlib-only read of ~/.syke/spaces.json into compact summaries."""
    raw = _read_json_safe(home / ".syke" / "spaces.json", {})
    items = raw.get("spaces") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        sp_id = str(item.get("id") or "").strip().lower()
        if not sp_id or sp_id in seen or not _SPACE_ID_RE.match(sp_id):
            continue
        seen.add(sp_id)
        sp_name = str(item.get("name") or sp_id).strip()[:64] or sp_id
        local_only = bool(item.get("local_only", False))
        if str(item.get("sync") or "").strip().lower() == "local_only":
            local_only = True
        raw_roots = item.get("roots")
        roots_count = (
            sum(1 for r in raw_roots if isinstance(r, str) and r.strip())
            if isinstance(raw_roots, list)
            else 0
        )
        out.append(
            {
                "id": sp_id,
                "name": sp_name,
                "local_only": local_only,
                "roots_count": roots_count,
            }
        )
    return out


def _apply_colliding_peer_invoke_targets(peers_list: list[dict[str, Any]]) -> None:
    """When two active peers share a name (case-insensitive), use pubkey_prefix in invoke."""
    name_counts: dict[str, int] = {}
    for p in peers_list:
        key = str(p.get("name") or "").strip().lower()
        if key:
            name_counts[key] = name_counts.get(key, 0) + 1
    for p in peers_list:
        key = str(p.get("name") or "").strip().lower()
        pk_prefix = str(p.get("pubkey_prefix") or "").strip()
        if name_counts.get(key, 0) > 1 and pk_prefix:
            inv: dict[str, str] = {
                "inspect": f"syke peers inspect {pk_prefix} --json",
                "ping": f"syke peers ping {pk_prefix} --json",
            }
            if p.get("can_ask"):
                inv["ask"] = f'syke ask --on {pk_prefix} "<question>" --json'
            if int(p.get("cached_notes_count") or 0) > 0:
                inv["notes"] = f"syke peers notes --from {pk_prefix} --json"
            p["invoke"] = inv


def _normalize_snapshot_peer(raw: dict[str, Any], now: int) -> dict[str, Any]:
    pname = str(raw.get("name") or raw.get("peer_name") or raw.get("pubkey_prefix") or "peer")
    pk = str(raw.get("pubkey_prefix") or raw.get("pubkey") or "")[:12]
    pos = str(raw.get("os") or raw.get("os_name") or "unknown")
    caps = raw.get("capabilities") if isinstance(raw.get("capabilities"), dict) else {}
    is_browser = any(
        m in pos.lower() for m in ("browser", "ipad", "iphone", "macintel", "ios", "android")
    ) or bool(_NON_ASKABLE_NAME_RE.match(pname.strip().lower()))
    can_ask = bool(raw.get("can_ask", caps.get("remote_ask", not is_browser)))
    last_seen = int(raw.get("last_seen_at") or 0)
    liveness = str(raw.get("liveness") or _classify_liveness(last_seen, now))
    notes_cnt = int(raw.get("cached_notes_count") or 0)
    invoke = dict(raw["invoke"]) if isinstance(raw.get("invoke"), dict) else {}
    invoke.setdefault("inspect", f"syke peers inspect {pname} --json")
    invoke.setdefault("ping", f"syke peers ping {pname} --json")
    if can_ask:
        invoke.setdefault("ask", f'syke ask --on {pname} "<question>" --json')
    if notes_cnt > 0:
        invoke.setdefault("notes", f"syke peers notes --from {pname} --json")
    return {
        "name": pname,
        "pubkey_prefix": pk,
        "peer_kind": str(raw.get("peer_kind") or "own_device"),
        "os": pos,
        "is_admin": bool(raw.get("is_admin", False)),
        "liveness": liveness,
        "last_seen_at": last_seen or None,
        "last_seen_age_s": (
            raw["last_seen_age_s"]
            if "last_seen_age_s" in raw
            else (max(0, now - last_seen) if last_seen else None)
        ),
        "can_ask": can_ask,
        "capabilities": caps,
        "cached_notes_count": notes_cnt,
        "notes_md_path": raw.get("notes_md_path"),
        "invoke": invoke,
    }


def _peer_is_askable(info: dict[str, Any], card: dict[str, Any] | None = None) -> bool:
    if "can_ask" in info:
        return bool(info["can_ask"])
    card_obj = card or {}
    os_name = str(info.get("os") or card_obj.get("os_name") or info.get("os_name") or "unknown")
    peer_name = str(info.get("name") or card_obj.get("peer_name") or "").strip().lower()
    caps_raw = info.get("capabilities")
    if not isinstance(caps_raw, dict):
        caps_raw = card_obj.get("capabilities")
    caps = caps_raw if isinstance(caps_raw, dict) else {}
    is_browser = any(
        m in os_name.lower() for m in ("browser", "ipad", "iphone", "macintel", "ios", "android")
    ) or bool(_NON_ASKABLE_NAME_RE.match(peer_name))
    return bool(caps.get("remote_ask", not is_browser))


def _live_peer_names(
    root: Path,
    *,
    user_id: str | None = None,
    askable_only: bool = False,
) -> list[str]:
    """Return paired peer names without crashing when ~/.syke/network is sandbox-denied."""
    if _is_network_dir_denied(root):
        uid = user_id or os.environ.get("SYKE_USER", "").strip() or "default"
        snap = _fetch_daemon_status_snapshot(uid)
        if isinstance(snap, dict):
            src = snap.get("data") if isinstance(snap.get("data"), dict) else snap
            raw_peers = src.get("peers") if isinstance(src, dict) else None
            if isinstance(raw_peers, list):
                return [
                    str(p.get("name") or p.get("pubkey_prefix") or "")
                    for p in raw_peers
                    if isinstance(p, dict)
                    and (p.get("name") or p.get("pubkey_prefix"))
                    and (not askable_only or _peer_is_askable(p))
                ]
        try:
            from syke.daemon.ipc import daemon_peer_list

            plist = daemon_peer_list(uid)
            raw_peers = plist.get("peers") if isinstance(plist, dict) else None
            if isinstance(raw_peers, list):
                return [
                    str(p.get("name") or p.get("pubkey_prefix") or "")
                    for p in raw_peers
                    if isinstance(p, dict)
                    and (p.get("name") or p.get("pubkey_prefix"))
                    and (not askable_only or _peer_is_askable(p))
                ]
        except (ImportError, *_ipc_catch_types()):
            return []
        return []

    devices = _read_json_safe(root / ".syke" / "network" / "devices.json", {})
    revoked = devices.get("revoked", {}) if isinstance(devices, dict) else {}
    peers_raw = devices.get("peers", {}) if isinstance(devices, dict) else {}
    cards_by_pk: dict[str, dict[str, Any]] = {}
    if askable_only and isinstance(peers_raw, dict) and peers_raw:
        cards_by_pk, _ = _fast_peer_state_probe(root, int(time.time()))
    out: list[str] = []
    for pk, info in peers_raw.items() if isinstance(peers_raw, dict) else ():
        pk_lc = str(pk).lower()
        if pk_lc in revoked or not isinstance(info, dict):
            continue
        if askable_only and not _peer_is_askable(info, cards_by_pk.get(pk_lc)):
            continue
        out.append(str(info.get("name") or pk_lc[:12]))
    return out


def build_orientation_payload(
    user_id: str,
    *,
    home: Path | None = None,
    write_cache: bool = True,
    allow_ipc_fallback: bool = True,
) -> dict[str, Any]:
    """Build the <50ms Agent Orientation Card (identity, peers, pages, health, actions)."""
    t0 = time.monotonic()
    now = int(time.time())
    root = _home_path(home)
    network_denied = _is_network_dir_denied(root)

    snapshot: dict[str, Any] | None = None
    if network_denied and allow_ipc_fallback:
        snapshot = _fetch_daemon_status_snapshot(user_id)
        if (
            isinstance(snapshot, dict)
            and snapshot.get("schema") == "syke.orientation.v1"
            and isinstance(snapshot.get("data"), dict)
        ):
            out = dict(snapshot)
            out["data"] = dict(snapshot["data"])
            out["data"].setdefault("spaces", _fast_spaces_probe(root))
            if isinstance(out["data"].get("peers"), list):
                _apply_colliding_peer_invoke_targets(out["data"]["peers"])
            out.setdefault("ok", True)
            out.setdefault("command", "syke --json")
            out["timing_ms"] = int((time.monotonic() - t0) * 1000)
            if write_cache:
                _write_orientation_cache(root, out)
            return out

    if network_denied:
        net_cfg_raw: dict[str, Any] = {}
        devices: dict[str, Any] = {}
        peer_cards: dict[str, dict[str, Any]] = {}
        notes_counts: dict[str, int] = {}
        pages_net: dict[str, Any] = {
            "local_saved": 0,
            "peer_synced_extra": 0,
            "total_pages": 0,
            "outbox_pending": 0,
            "dead_letter_outbox": 0,
            "pending_remote_jobs": 0,
            "last_sync_ts": 0,
        }
    else:
        net_cfg_raw = _read_json_safe(root / ".syke" / "network" / "config.json", {})
        if not isinstance(net_cfg_raw, dict):
            net_cfg_raw = {}
        devices = _read_json_safe(root / ".syke" / "network" / "devices.json", {})
        if not isinstance(devices, dict):
            devices = {}
        peer_cards, notes_counts = _fast_peer_state_probe(root, now)
        pages_net = _fast_outbox_and_pages_probe(root, now)

    relay_url = (
        os.environ.get("SYKE_RELAY_URL", "").strip()
        or str(net_cfg_raw.get("relay_url") or "https://relay.mysyke.com")
    ).rstrip("/")
    viewer_url = (
        os.environ.get("SYKE_VIEWER_URL", "").strip()
        or str(net_cfg_raw.get("viewer_url") or "https://view.mysyke.com")
    ).rstrip("/")
    public_url = (
        os.environ.get("SYKE_PUBLIC_URL", "").strip()
        or str(net_cfg_raw.get("public_url") or "https://p.mysyke.com")
    ).rstrip("/")
    # Mirrors syke.net.keys.is_relay_configured without importing nostr_sdk; unknown in sandbox.
    relay_configured: bool | None = (
        None
        if network_denied
        else bool(
            os.environ.get("SYKE_RELAY_URL", "").strip()
            or str(net_cfg_raw.get("relay_url") or "").strip()
            or _is_file_safe(root / ".syke" / "network" / "devices.json")
        )
    )

    this_dev = devices.get("this_device") if isinstance(devices.get("this_device"), dict) else {}
    revoked = devices.get("revoked") if isinstance(devices.get("revoked"), dict) else {}
    peers_raw = devices.get("peers") if isinstance(devices.get("peers"), dict) else {}

    daemon_info = _fast_daemon_probe(user_id, root)
    provider_info = _fast_provider_probe(root)
    memex_info = _fast_memex_probe(root, now)
    spaces_list = _fast_spaces_probe(root)

    owner_pk = str(devices.get("owner_pubkey") or "")
    this_name = str(this_dev.get("name") or socket.gethostname().split(".")[0] or "this-machine")
    this_pk = str(this_dev.get("pubkey") or "")
    this_os = str(this_dev.get("os") or platform.system() or sys.platform)
    is_admin = bool(devices.get("is_owner_host"))

    peers_list: list[dict[str, Any]] = []
    askable_peers: list[str] = []
    active_peer_entries: list[tuple[str, dict[str, Any], dict[str, Any], str]] = []
    name_counts: dict[str, int] = {}
    for pk, info in peers_raw.items():
        pk_lc = str(pk).lower()
        if pk_lc in revoked or not isinstance(info, dict):
            continue
        card = peer_cards.get(pk_lc, {})
        pname = str(info.get("name") or card.get("peer_name") or pk_lc[:12])
        name_key = pname.strip().lower()
        name_counts[name_key] = name_counts.get(name_key, 0) + 1
        active_peer_entries.append((pk_lc, info, card, pname))

    for pk_lc, info, card, pname in active_peer_entries:
        pos = str(info.get("os") or card.get("os_name") or "unknown")
        caps = card.get("capabilities") if isinstance(card.get("capabilities"), dict) else {}
        is_browser = any(
            m in pos.lower() for m in ("browser", "ipad", "iphone", "macintel", "ios", "android")
        ) or bool(_NON_ASKABLE_NAME_RE.match(pname.strip().lower()))
        can_ask = bool(caps.get("remote_ask", not is_browser))
        last_seen = int(card.get("last_seen_at") or 0)
        liveness = _classify_liveness(last_seen, now)
        notes_cnt = notes_counts.get(pk_lc, 0)
        md_file = root / ".syke" / "mesh" / "peers" / _safe_peer_md_name(pname, pk_lc)
        invoke_target = pk_lc[:12] if name_counts.get(pname.strip().lower(), 0) > 1 else pname
        invoke: dict[str, str] = {
            "inspect": f"syke peers inspect {invoke_target} --json",
            "ping": f"syke peers ping {invoke_target} --json",
        }
        if can_ask:
            askable_peers.append(invoke_target)
            invoke["ask"] = f'syke ask --on {invoke_target} "<question>" --json'
        if notes_cnt > 0:
            invoke["notes"] = f"syke peers notes --from {invoke_target} --json"

        peers_list.append(
            {
                "name": pname,
                "pubkey_prefix": pk_lc[:12],
                "peer_kind": str(info.get("peer_kind") or info.get("role") or "own_device"),
                "os": pos,
                "is_admin": bool(info.get("is_admin", False)),
                "liveness": liveness,
                "last_seen_at": last_seen or None,
                "last_seen_age_s": max(0, now - last_seen) if last_seen else None,
                "can_ask": can_ask,
                "capabilities": caps,
                "cached_notes_count": notes_cnt,
                "notes_md_path": str(md_file) if _is_file_safe(md_file) else None,
                "invoke": invoke,
            }
        )

    sync_active_override: bool | None = None
    snapshot_warnings: list[str] | None = None
    if isinstance(snapshot, dict):
        snap_src = snapshot["data"] if isinstance(snapshot.get("data"), dict) else snapshot
        if isinstance(snap_src, dict):
            daemon_info["running"] = True
            daemon_info["ipc_reachable"] = True
            snap_machine = (
                snap_src.get("this_machine")
                if isinstance(snap_src.get("this_machine"), dict)
                else {}
            )
            if snap_machine.get("name"):
                this_name = str(snap_machine["name"])
            if snap_machine.get("os"):
                this_os = str(snap_machine["os"])
            if "is_admin" in snap_machine:
                is_admin = bool(snap_machine["is_admin"])
            if snap_machine.get("pubkey_prefix"):
                this_pk = str(snap_machine["pubkey_prefix"])

            snap_daemon = snap_src.get("daemon") or snap_machine.get("daemon")
            if isinstance(snap_daemon, dict):
                daemon_info.update(snap_daemon)
            snap_prov = snap_src.get("provider") or snap_machine.get("provider")
            if isinstance(snap_prov, dict):
                provider_info.update(snap_prov)
            snap_memex = snap_src.get("memex") or snap_machine.get("memex")
            if isinstance(snap_memex, dict):
                memex_info.update(snap_memex)

            snap_person = snap_src.get("person") if isinstance(snap_src.get("person"), dict) else {}
            if snap_person.get("owner_pubkey_prefix"):
                owner_pk = str(snap_person["owner_pubkey_prefix"])
            elif snap_src.get("owner_pubkey"):
                owner_pk = str(snap_src["owner_pubkey"])

            if isinstance(snap_src.get("peers"), list):
                peers_list = [
                    _normalize_snapshot_peer(p, now)
                    for p in snap_src["peers"]
                    if isinstance(p, dict)
                ]
                _apply_colliding_peer_invoke_targets(peers_list)
                snap_name_counts: dict[str, int] = {}
                for p in peers_list:
                    key = str(p.get("name") or "").strip().lower()
                    snap_name_counts[key] = snap_name_counts.get(key, 0) + 1
                askable_peers = [
                    (
                        str(p["pubkey_prefix"])
                        if snap_name_counts.get(str(p.get("name") or "").strip().lower(), 0) > 1
                        and p.get("pubkey_prefix")
                        else str(p["name"])
                    )
                    for p in peers_list
                    if p.get("can_ask")
                ]

            snap_pages = snap_src.get("pages")
            if isinstance(snap_pages, dict):
                if "local_saved" in snap_pages:
                    pages_net["local_saved"] = int(snap_pages["local_saved"] or 0)
                if "peer_synced" in snap_pages:
                    pages_net["peer_synced_extra"] = int(snap_pages["peer_synced"] or 0)
                elif "peer_synced_extra" in snap_pages:
                    pages_net["peer_synced_extra"] = int(snap_pages["peer_synced_extra"] or 0)
                if "total" in snap_pages:
                    pages_net["total_pages"] = int(snap_pages["total"] or 0)
                elif "total_pages" in snap_pages:
                    pages_net["total_pages"] = int(snap_pages["total_pages"] or 0)
                else:
                    pages_net["total_pages"] = (
                        pages_net["local_saved"] + pages_net["peer_synced_extra"]
                    )
                if snap_pages.get("viewer_url"):
                    viewer_url = str(snap_pages["viewer_url"]).rstrip("/")

            snap_net = snap_src.get("network")
            if isinstance(snap_net, dict):
                if "sync_active" in snap_net:
                    sync_active_override = bool(snap_net["sync_active"])
                if snap_net.get("relay_url"):
                    relay_url = str(snap_net["relay_url"]).rstrip("/")
                if snap_net.get("public_url"):
                    public_url = str(snap_net["public_url"]).rstrip("/")
                for key_in, key_out in (
                    ("outbox_pending", "outbox_pending"),
                    ("dead_letter_outbox", "dead_letter_outbox"),
                    ("pending_remote_jobs", "pending_remote_jobs"),
                    ("last_sync_at", "last_sync_ts"),
                    ("last_sync_ts", "last_sync_ts"),
                ):
                    if key_in in snap_net and snap_net[key_in] is not None:
                        pages_net[key_out] = int(snap_net[key_in])

            snap_health = snap_src.get("health")
            if isinstance(snap_health, dict) and isinstance(snap_health.get("warnings"), list):
                snapshot_warnings = [str(w) for w in snap_health["warnings"]]

    sync_active = (
        sync_active_override if sync_active_override is not None else bool(owner_pk and peers_list)
    )
    db_exists = _is_file_safe(root / ".syke" / "workspace" / "syke.db")
    setup_complete = bool(provider_info["configured"] and db_exists and daemon_info["running"])

    warnings: list[str] = list(snapshot_warnings) if snapshot_warnings is not None else []
    next_actions: list[dict[str, str]] = []
    if network_denied and snapshot is None:
        warnings.append("Network metadata unavailable in sandbox (daemon IPC unreachable)")
    if not provider_info["configured"] and snapshot_warnings is None:
        warnings.append("No LLM provider configured")
    if not daemon_info["running"] and snapshot_warnings is None:
        warnings.append("Background daemon is not running")
    if sys.platform == "darwin" and snapshot_warnings is None:
        fs_state = _macos_filesystem_access_health_status(root)
        if isinstance(fs_state, dict) and fs_state.get("status") == "blocked":
            fs_detail = str(fs_state.get("detail") or "macOS protected-folder access blocked")
            warnings.append(f"Protected folders blocked: {fs_detail}")
    if pages_net["dead_letter_outbox"] > 0 and snapshot_warnings is None:
        warnings.append(f"{pages_net['dead_letter_outbox']} outbound message(s) in dead-letter")

    fresh_machine = not provider_info["configured"] or not db_exists
    if fresh_machine:
        next_actions.append(
            {
                "intent": "complete_setup",
                "command": "syke setup --agent",
                "safety": "auto_allowed",
                "why": "Configure provider, initialize local workspace, and start background Syke",
            }
        )
        if askable_peers:
            target = askable_peers[0]
            next_actions.append(
                {
                    "intent": "ask_peer_without_ssh",
                    "command": f'syke ask --on {target} "<question>" --json',
                    "safety": "auto_allowed",
                    "why": f"Query {target}'s own Syke brain over E2EE relay (never SSH)",
                }
            )
    else:
        if not daemon_info["running"]:
            next_actions.append(
                {
                    "intent": "start_daemon",
                    "command": "syke setup daemon start",
                    "safety": "auto_allowed",
                    "why": "Daemon powers warm asks, synthesis, and automatic peer sync",
                }
            )
        if pages_net["dead_letter_outbox"] > 0:
            next_actions.append(
                {
                    "intent": "diagnose_health",
                    "command": "syke trust doctor --json",
                    "safety": "auto_allowed",
                    "why": "Inspect failed outbox deliveries and daemon health",
                }
            )
        if memex_info["present"]:
            next_actions.append(
                {
                    "intent": "read_memex",
                    "command": "syke memex",
                    "safety": "auto_allowed",
                    "why": "Fast orientation from local MEMEX.md",
                }
            )
        if askable_peers:
            target = askable_peers[0]
            next_actions.append(
                {
                    "intent": "ask_peer_without_ssh",
                    "command": f'syke ask --on {target} "<question>" --json',
                    "safety": "auto_allowed",
                    "why": f"Query {target}'s own Syke brain over E2EE relay (never SSH)",
                }
            )
        elif setup_complete and not peers_list:
            next_actions.append(
                {
                    "intent": "join_existing_mesh",
                    "command": "syke peers join <invite>",
                    "safety": "human_gated",
                    "why": "Connect this machine to an existing Syke mesh using an invite code",
                }
            )
            next_actions.append(
                {
                    "intent": "pair_another_device",
                    "command": "syke peers pair",
                    "safety": "human_gated",
                    "why": "Pair another machine, phone, or browser with a 6-digit safety code",
                }
            )
    next_actions.append(
        {
            "intent": "discover_anything",
            "command": 'syke --search "<what you want to do>" --json',
            "safety": "auto_allowed",
            "why": "Find any command, flag, or maintenance action offline in <50ms",
        }
    )

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    payload: dict[str, Any] = {
        "schema": "syke.orientation.v1",
        "ok": True,
        "command": "syke --json",
        "timing_ms": elapsed_ms,
        "data": {
            "about": (
                "Syke is the owner's local-first personal memory sidekick and E2EE peer mesh. "
                "Each machine owns its own independent syke.db (never merged). "
                "Always use Syke CLI commands instead of SSH or raw SQLite reads."
            ),
            "version": __version__,
            "protocol": "syke.protocol.v2",
            "person": {
                "user_id": user_id,
                "owner_pubkey_prefix": owner_pk[:12] if owner_pk else None,
            },
            "this_machine": {
                "name": this_name,
                "os": this_os,
                "is_admin": is_admin,
                "pubkey_prefix": this_pk[:12] if this_pk else None,
                "provider": provider_info,
                "daemon": daemon_info,
                "memex": memex_info,
                "capabilities": ["memex", "ask", "record", "pages", "peers"],
            },
            "peers": peers_list,
            "spaces": spaces_list,
            "pages": {
                "total": pages_net["total_pages"],
                "local_saved": pages_net["local_saved"],
                "peer_synced": pages_net["peer_synced_extra"],
                "local_url": _fast_local_web_url(),
                "viewer_url": viewer_url,
                "commands": {
                    "save": 'syke page save <file.html> --title "..." --json',
                    "list": "syke page list --json",
                    "open": "syke page open",
                    "remove": "syke page remove <id>",
                },
            },
            "network": {
                "sync_active": sync_active,
                "relay_url": relay_url,
                "relay_configured": relay_configured,
                "public_url": public_url,
                "outbox_pending": pages_net["outbox_pending"],
                "dead_letter_outbox": pages_net["dead_letter_outbox"],
                "pending_remote_jobs": pages_net["pending_remote_jobs"],
                "last_sync_at": pages_net["last_sync_ts"] or None,
                "sleeping_device_transmits_bytes": 0,
            },
            "lifecycle": {
                "setup_complete": setup_complete,
                "doctor_command": "syke trust doctor --json",
                "repair_command": "syke trust doctor --fix --json",
                "harnesses_command": "syke setup harnesses --fix --json",
                "daemon_restart_command": "syke setup daemon restart",
                "pi_status_command": "syke setup pi status --check --json",
                "pi_upgrade_command": "syke setup pi upgrade --version latest --json",
                "update_command": "syke setup update",
                "config_command": "syke setup config show --json",
                "relay_check_command": "syke setup relay check --json",
            },
            "commands": {
                "memex": "Read local MEMEX.md, refresh synthesis, open timeline, view trends",
                "ask": "Full-quality recall locally or on any peer (--on <peer|auto>, --job <id>)",
                "record": "Remember a durable note locally (pass --share to send to peers now)",
                "page": "Save/list/open/remove in-place private HTML pages across your devices",
                "peers": "List/inspect/ping/pair/revoke peers, read peer notes, force sync",
                "share": "[HUMAN-GATED] Create external private friend link or public web page",
                "trust": "Security boundary audit, full health doctor (--fix), cost, search, panic",
                "setup": (
                    "Onboarding (--agent), provider auth, Pi runtime (pi), daemon, web, spaces, "
                    "unified config, self-hosted relay, harnesses, update"
                ),
            },
            "safety_policy": {
                "auto_allowed": [
                    "syke --json",
                    "syke --search",
                    "syke <cmd> --schema",
                    "syke memex",
                    "syke ask",
                    "syke ask --on <peer>",
                    "syke record",
                    "syke page save",
                    "syke page list",
                    "syke page open",
                    "syke page remove",
                    "syke peers",
                    "syke peers inspect",
                    "syke peers notes",
                    "syke peers ping",
                    "syke peers sync",
                    "syke trust",
                    "syke trust doctor",
                    "syke setup --agent",
                    "syke setup pi status",
                    "syke setup pi upgrade",
                    "syke setup harnesses --fix",
                ],
                "human_gated": [
                    "syke share",
                    "syke share --public",
                    "syke page save --direct-key",
                    "syke peers pair",
                    "syke peers join",
                    "syke peers revoke",
                    "syke trust panic",
                ],
                "never_allowed_for_agents": [
                    "syke share --public --yes",
                    "syke share --approve",
                    "recording credentials/.env/private keys",
                ],
                "zero_ssh_rule": (
                    "Never fall back to SSH to query a paired peer. "
                    "Use `syke ask --on <peer>` or `syke peers notes`."
                ),
            },
            "health": {
                "ok": len(warnings) == 0,
                "warnings": warnings,
            },
        },
        "error": None,
        "next_actions": next_actions,
    }
    if write_cache:
        _write_orientation_cache(root, payload)
    return payload


def render_human_orientation(payload: dict[str, Any]) -> str:
    """Render a clean, calm ~10-line plain-English orientation for bare `syke` (zero jargon)."""
    data = payload["data"]
    me = data["this_machine"]
    daemon = me["daemon"]
    prov = me["provider"]
    memex = me["memex"]
    peers = data["peers"]
    pages = data["pages"]
    health = data.get("health") if isinstance(data.get("health"), dict) else {}
    warnings = health.get("warnings") if isinstance(health.get("warnings"), list) else []

    prov_txt = f"{prov['id']} ({prov['model']})" if prov.get("configured") else "not set up yet"
    daemon_txt = f"running (PID {daemon['pid']})" if daemon.get("running") else "stopped"
    memex_txt = f"{memex['lines']} lines" if memex.get("present") else "not built yet"
    local_web_url = pages.get("local_url")

    if peers:
        p_counts: dict[str, int] = {}
        for p in peers:
            key = str(p.get("name") or "").strip().lower()
            p_counts[key] = p_counts.get(key, 0) + 1
        peer_bits = []
        for p in peers:
            adm = " [co-admin]" if p.get("is_admin") else ""
            pk_hint = (
                f" ({str(p['pubkey_prefix'])[:6]})"
                if p_counts.get(str(p.get("name") or "").strip().lower(), 0) > 1
                and p.get("pubkey_prefix")
                else ""
            )
            peer_bits.append(f"{p['name']}{pk_hint}{adm} ({p['liveness']})")
        peers_txt = ", ".join(peer_bits)
    else:
        peers_txt = "none yet (run `syke peers pair` to link another machine or device)"

    lines = [
        f"Syke v{data['version']} · {me['name']} ({data['person']['user_id']})",
        f"  Brain:   {memex_txt} · provider: {prov_txt}",
        f"  Daemon:  {daemon_txt}",
        f"  Peers:   {peers_txt}",
        (
            f"  Pages:   {pages['total']} saved "
            f"({pages['local_saved']} local, {pages['peer_synced']} synced)"
        ),
    ]
    if local_web_url:
        lines.append(f"  Web UI:  {local_web_url}")
    if warnings:
        first_warning = str(warnings[0])
        extra = f" (+{len(warnings) - 1} more)" if len(warnings) > 1 else ""
        lines.append(f"  Note:    {first_warning}{extra} (run `syke trust doctor`)")
    lines.extend(
        [
            "",
            "Quick commands:",
            "  syke memex                   Read your living memory map",
            '  syke ask "<question>"        Ask Syke (add --on <peer> to ask another machine)',
            "  syke page save <file.html>   Save an HTML page for your paired devices",
            (
                "  syke --help                  All 8 commands "
                "(agents: `syke --json` or `syke --search`)"
            ),
        ]
    )
    return "\n".join(lines)


# --- Runtime --schema Introspection ---

_SAFETY_TIERS: dict[str, str] = {
    "share": "human_gated",
    "peers pair": "human_gated",
    "peers join": "human_gated",
    "peers revoke": "human_gated",
    "trust panic": "human_gated",
}


def _param_schema(
    param: click.Parameter,
    dynamic_peers: list[str],
    askable_peers: list[str] | None = None,
) -> dict[str, Any]:
    info: dict[str, Any] = {
        "name": param.name,
        "kind": "option" if isinstance(param, click.Option) else "argument",
        "required": bool(param.required),
        "type": getattr(param.type, "name", "string"),
    }
    if isinstance(param, click.Option):
        info["flags"] = list(param.opts) + list(param.secondary_opts)
        info["is_flag"] = bool(param.is_flag)
        if param.help:
            info["help"] = param.help
    if isinstance(param.default, (str, int, float, bool, list, dict)):
        info["default"] = param.default
    if isinstance(param.type, click.Choice):
        info["choices"] = list(param.type.choices)
    if param.name == "on_peer":
        ask_targets = dynamic_peers if askable_peers is None else askable_peers
        if ask_targets:
            info["live_choices"] = ["local", "auto", *ask_targets]
        else:
            info["live_choices"] = ["local"]
    elif param.name in {"peer", "peer_name", "from_peer", "name_or_pubkey"} and dynamic_peers:
        info["live_choices"] = list(dynamic_peers)
    return info


def build_command_schema(
    root_group: click.Group,
    command_path: list[str],
    *,
    home: Path | None = None,
    user_id: str | None = None,
) -> dict[str, Any]:
    """Introspect live Click command/subcommand metadata into a compact agent JSON Schema."""
    root = _home_path(home)
    dynamic_peers = _live_peer_names(root, user_id=user_id, askable_only=False)
    askable_peers = _live_peer_names(root, user_id=user_id, askable_only=True)

    ctx = click.Context(root_group, info_name="syke")
    current: click.Command = root_group
    resolved_path: list[str] = []
    for part in command_path:
        if not isinstance(current, click.Group):
            break
        nxt = current.get_command(ctx, part)
        if nxt is None:
            return {
                "schema": "syke.schema.v1",
                "ok": False,
                "error": f"Unknown command path: {' '.join(command_path)}",
            }
        resolved_path.append(part)
        current = nxt
        ctx = click.Context(current, parent=ctx, info_name=part)

    full_key = " ".join(resolved_path)
    safety = (
        _SAFETY_TIERS.get(full_key)
        or (_SAFETY_TIERS.get(resolved_path[0]) if resolved_path else "auto_allowed")
        or "auto_allowed"
    )

    subcommands: dict[str, str] = {}
    if isinstance(current, click.Group):
        fast_map = getattr(current, "primary_help_map", None)
        if isinstance(fast_map, dict) and not resolved_path:
            subcommands = dict(fast_map)
        else:
            for sub_name in current.list_commands(ctx):
                sub_cmd = current.get_command(ctx, sub_name)
                if sub_cmd is None or sub_cmd.hidden:
                    continue
                subcommands[sub_name] = sub_cmd.get_short_help_str(limit=100) or ""

    return {
        "schema": "syke.schema.v1",
        "ok": True,
        "command": f"syke {full_key}".strip(),
        "summary": (
            current.short_help or (current.help or "").splitlines()[0]
            if (current.short_help or current.help)
            else ""
        ),
        "safety_tier": safety,
        "parameters": [
            _param_schema(p, dynamic_peers, askable_peers)
            for p in current.params
            if p.name not in {"help", "schema_flag"}
        ],
        "subcommands": subcommands,
        "live_peers": askable_peers if resolved_path[:1] == ["ask"] else dynamic_peers,
        "exit_codes": EXIT_CODE_DOCS,
    }


# --- Offline Capability & Intent Search (`syke --search "<intent>"`) ---

_CAPABILITY_INDEX: tuple[dict[str, Any], ...] = (
    {
        "command": "syke --json",
        "safety": "auto_allowed",
        "summary": "Instant <50ms orientation: who am I, peers, pages, health, and next actions",
        "keywords": [
            "orient",
            "discover",
            "what",
            "can",
            "do",
            "status",
            "overview",
            "hello",
            "start",
            "help",
            "capabilities",
        ],
    },
    {
        "command": "syke memex",
        "safety": "auto_allowed",
        "summary": "Read local living memory map (MEMEX.md)",
        "keywords": ["memex", "memory", "context", "summary", "map", "read", "orient", "projects"],
    },
    {
        "command": "syke memex refresh",
        "safety": "auto_allowed",
        "summary": "Run a local synthesis cycle to refresh MEMEX.md",
        "keywords": ["refresh", "synthesize", "sync", "rebuild", "update", "memex"],
    },
    {
        "command": "syke memex timeline",
        "safety": "auto_allowed",
        "summary": (
            "Open the local Syke web UI — Pages, Ask, Graph, and Pair Device (127.0.0.1:8765)"
        ),
        "keywords": [
            "web",
            "ui",
            "timeline",
            "browser",
            "dashboard",
            "graph",
            "pages",
            "ask",
            "pair",
        ],
    },
    {
        "command": "syke memex trends",
        "safety": "auto_allowed",
        "summary": "Inspect memory growth and synthesis trends",
        "keywords": ["trends", "observe", "metrics", "stats", "growth", "health"],
    },
    {
        "command": 'syke ask "<question>" --json',
        "safety": "auto_allowed",
        "summary": (
            "Ask local Syke a full-quality grounded question (--thinking <level>, default high)"
        ),
        "keywords": [
            "ask",
            "question",
            "recall",
            "history",
            "remember",
            "find",
            "search",
            "memory",
            "thinking",
            "reasoning",
            "effort",
        ],
    },
    {
        "command": 'syke ask --on <peer> "<question>" --json',
        "safety": "auto_allowed",
        "summary": "Ask a paired peer machine (zero SSH, E2EE over relay, full quality)",
        "keywords": [
            "ask",
            "peer",
            "remote",
            "ssh",
            "other",
            "machine",
            "talk",
            "laptop",
            "desktop",
            "server",
            "online",
            "thinking",
            "reasoning",
            "effort",
        ],
        "note": "Zero SSH required — talks directly to the peer's Syke over your encrypted relay.",
    },
    {
        "command": "syke ask --jobs --json",
        "safety": "auto_allowed",
        "summary": "Check status or retrieve answers from queued/async peer asks",
        "keywords": [
            "job",
            "jobs",
            "async",
            "queued",
            "pending",
            "asleep",
            "offline",
            "poll",
            "resume",
        ],
    },
    {
        "command": 'syke record "<note>" --json',
        "safety": "auto_allowed",
        "summary": (
            "Save a durable decision, preference, or milestone to local Syke "
            "(add --share to send to peers immediately)"
        ),
        "keywords": ["record", "remember", "save", "note", "decision", "milestone", "log", "share"],
    },
    {
        "command": 'syke page save <file.html> --title "..." --json',
        "safety": "auto_allowed",
        "summary": (
            "Bundle & encrypt an in-place HTML page for your paired devices "
            "(returns key-free #page=<id>)"
        ),
        "keywords": [
            "page",
            "save",
            "html",
            "phone",
            "tablet",
            "mobile",
            "browser",
            "device",
            "visual",
            "report",
            "artifact",
            "view",
        ],
    },
    {
        "command": "syke page list --json",
        "safety": "auto_allowed",
        "summary": "List all saved pages across your devices (local + peer-synced)",
        "keywords": ["page", "pages", "list", "saved", "phone", "tablet", "browser", "html"],
    },
    {
        "command": "syke page open [page_id]",
        "safety": "auto_allowed",
        "summary": (
            "Open or print key-free local viewer URL (127.0.0.1:8765/#page=<id>) "
            "via running daemon; --standalone is human-only"
        ),
        "keywords": ["page", "open", "view", "viewer", "local", "preview", "browser"],
        "note": (
            "Non-blocking with daemon running; --standalone launches a human-only local server."
        ),
    },
    {
        "command": "syke memex --peer <name> --json",
        "safety": "auto_allowed",
        "summary": (
            "Read a paired peer's cached scope, active projects, and peer notes (<20ms, zero SSH)"
        ),
        "keywords": ["memex", "peer", "machine", "projects", "scope", "notes", "sibling"],
    },
    {
        "command": "syke page remove <id> [--keep-remote]",
        "safety": "auto_allowed",
        "summary": (
            "Remove a saved page across your devices (deletes encrypted relay blob by default)"
        ),
        "keywords": ["page", "remove", "delete", "unpin", "drop"],
    },
    {
        "command": "syke peers --json",
        "safety": "auto_allowed",
        "summary": "List paired machines & browsers, co-admin roles, capabilities, and liveness",
        "keywords": [
            "peers",
            "devices",
            "machines",
            "list",
            "fleet",
            "phone",
            "tablet",
            "browser",
            "paired",
        ],
    },
    {
        "command": "syke peers notes --json",
        "safety": "auto_allowed",
        "summary": "Read partitioned summary notes received from paired peers (<20ms, zero SSH)",
        "keywords": [
            "peers",
            "notes",
            "updates",
            "what",
            "happened",
            "other",
            "machine",
            "sync",
        ],
    },
    {
        "command": "syke peers ping --json",
        "safety": "auto_allowed",
        "summary": "Live E2EE ping-pong check to see which paired machines are awake right now",
        "keywords": ["ping", "awake", "online", "alive", "liveness", "reachable", "peers"],
    },
    {
        "command": "syke peers pair [--browser]",
        "safety": "human_gated",
        "summary": "Create a 5-minute 6-digit safety code invite to pair another device (zero SSH)",
        "keywords": [
            "pair",
            "link",
            "connect",
            "add",
            "device",
            "phone",
            "tablet",
            "browser",
            "machine",
            "coadmin",
            "existing",
            "mesh",
            "new",
            "computer",
            "another",
            "setup",
            "sync",
        ],
    },
    {
        "command": "syke peers join <invite>",
        "safety": "human_gated",
        "summary": "Join an existing Syke mesh on a second machine using a pairing code",
        "keywords": [
            "join",
            "pair",
            "link",
            "second",
            "laptop",
            "desktop",
            "machine",
            "existing",
            "mesh",
            "new",
            "computer",
            "connect",
            "another",
            "setup",
            "sync",
        ],
    },
    {
        "command": "syke peers revoke <name>",
        "safety": "human_gated",
        "summary": (
            "Revoke a lost or unwanted device immediately (updates relay allowlist & roster)"
        ),
        "keywords": ["revoke", "remove", "lost", "stolen", "unpair", "kick", "block", "device"],
    },
    {
        "command": "syke peers sync [--backfill]",
        "safety": "auto_allowed",
        "summary": "Trigger an immediate encrypted sync cycle or backfill saved pages to peers",
        "keywords": ["sync", "backfill", "flush", "outbox", "peers", "catchup"],
    },
    {
        "command": "syke share <file.html>",
        "safety": "human_gated",
        "summary": (
            "[HUMAN-GATED] Create an encrypted friend link or (--public --slug) public web page"
        ),
        "keywords": ["share", "friend", "public", "publish", "external", "link", "url", "internet"],
    },
    {
        "command": "syke share revoke <sha_or_slug> [--public]",
        "safety": "human_gated",
        "summary": (
            "[HUMAN-GATED] Delete a shared friend blob or public static page from your relay"
        ),
        "keywords": ["share", "revoke", "unpublish", "delete", "public", "friend"],
    },
    {
        "command": "syke trust --json",
        "safety": "auto_allowed",
        "summary": "Plain-English security & network boundary audit (keys, relay, data boundaries)",
        "keywords": ["trust", "security", "privacy", "audit", "boundaries", "relay", "keys"],
    },
    {
        "command": "syke trust doctor --fix --json",
        "safety": "auto_allowed",
        "summary": (
            "Full health check & automatic repair for skills, hooks, adapters, "
            "daemon, DB, and network"
        ),
        "keywords": [
            "doctor",
            "fix",
            "repair",
            "broken",
            "health",
            "check",
            "diagnose",
            "hooks",
            "skills",
            "drift",
            "maintenance",
        ],
    },
    {
        "command": "syke trust cost --json",
        "safety": "auto_allowed",
        "summary": "Show cumulative LLM token usage and USD spend",
        "keywords": ["cost", "spend", "tokens", "billing", "usage", "usd"],
    },
    {
        "command": "syke setup --agent",
        "safety": "auto_allowed",
        "summary": (
            "Non-interactive agent onboarding state machine (runtime, provider, daemon, harnesses)"
        ),
        "keywords": ["setup", "install", "onboard", "init", "fresh", "bootstrap", "new", "machine"],
    },
    {
        "command": "syke setup auth status --json",
        "safety": "auto_allowed",
        "summary": "Inspect or configure LLM provider auth (OAuth or API key)",
        "keywords": ["auth", "login", "provider", "key", "model", "oauth", "anthropic", "openai"],
    },
    {
        "command": "syke setup pi status [--check] --json",
        "safety": "auto_allowed",
        "summary": "Show installed Pi runtime version and optionally check npm for Pi updates",
        "keywords": [
            "pi",
            "runtime",
            "version",
            "status",
            "check",
            "updates",
            "coding-agent",
            "node",
            "setup",
        ],
    },
    {
        "command": "syke setup pi upgrade [--version latest] --json",
        "safety": "auto_allowed",
        "summary": "Stage, smoke-test, and atomically upgrade Syke's local Pi runtime",
        "keywords": [
            "pi",
            "runtime",
            "upgrade",
            "update",
            "version",
            "latest",
            "coding-agent",
            "setup",
        ],
    },
    {
        "command": "syke setup daemon restart",
        "safety": "auto_allowed",
        "summary": "Start, stop, restart, inspect, or tail logs of the Syke background service",
        "keywords": [
            "daemon",
            "service",
            "restart",
            "start",
            "stop",
            "logs",
            "background",
            "launchd",
            "systemd",
        ],
    },
    {
        "command": "syke setup web --open",
        "safety": "auto_allowed",
        "summary": (
            "Open or check the local Syke Web UI (127.0.0.1:8765 — Ask, Pages, Graph, Pair Device)"
        ),
        "keywords": [
            "web",
            "ui",
            "browser",
            "local",
            "open",
            "dashboard",
            "chat",
            "threads",
            "pages",
            "pair",
            "127.0.0.1",
            "8765",
        ],
    },
    {
        "command": "syke setup spaces [list|add|remove|check] --json",
        "safety": "auto_allowed",
        "summary": (
            "Manage isolated workspace Spaces in ~/.syke/spaces.json "
            "(including strict --local local-only walls)"
        ),
        "keywords": [
            "space",
            "spaces",
            "workspace",
            "isolation",
            "local-only",
            "local_only",
            "wall",
            "boundary",
            "client",
            "project",
            "scope",
        ],
    },
    {
        "command": "syke setup relay id --json",
        "safety": "auto_allowed",
        "summary": (
            "Print your owner pubkey as a SYKE_OWNER_PUBKEYS line for a self-hosted relay "
            "(creates the key on a fresh machine)"
        ),
        "keywords": [
            "relay",
            "self-host",
            "selfhost",
            "host",
            "own",
            "server",
            "docker",
            "vps",
            "owner",
            "pubkey",
            "allowlist",
            "id",
        ],
    },
    {
        "command": "syke setup relay use <url> --json",
        "safety": "auto_allowed",
        "summary": (
            "Point this machine at your own relay (https:// or wss://) and check it accepts you"
        ),
        "keywords": [
            "relay",
            "self-host",
            "selfhost",
            "own",
            "switch",
            "point",
            "url",
            "server",
            "docker",
            "fly",
        ],
    },
    {
        "command": "syke setup relay check --json",
        "safety": "auto_allowed",
        "summary": "Check the relay is reachable and accepts this machine's key (no writes)",
        "keywords": [
            "relay",
            "check",
            "health",
            "healthz",
            "reachable",
            "restricted",
            "403",
            "allowlist",
            "self-host",
        ],
    },
    {
        "command": "syke setup config show --json",
        "safety": "auto_allowed",
        "summary": "View or edit unified local + relay/viewer/public URL configuration",
        "keywords": ["config", "settings", "relay", "viewer", "url", "timezone", "interval"],
    },
    {
        "command": "syke setup harnesses --fix --json",
        "safety": "auto_allowed",
        "summary": (
            "Install or repair Syke skills, hooks, and adapters for "
            "AGY, Claude Code, Codex, Cursor, Copilot"
        ),
        "keywords": [
            "harness",
            "harnesses",
            "hooks",
            "skills",
            "adapters",
            "connect",
            "claude",
            "codex",
            "agy",
            "antigravity",
        ],
    },
    {
        "command": "syke setup update",
        "safety": "auto_allowed",
        "summary": "Upgrade Syke, refresh skills/hooks, and restart daemon cleanly",
        "keywords": ["update", "upgrade", "reinstall", "version", "latest", "self-update"],
    },
    {
        "command": "syke trust panic",
        "safety": "human_gated",
        "summary": (
            "[HUMAN-GATED] Emergency stop: stop daemon, pause network sync, show revocation steps"
        ),
        "keywords": ["panic", "emergency", "kill", "stop", "breach", "compromised", "lockdown"],
    },
)


_SEARCH_STOP_WORDS = frozenset({"syke", "with", "to", "a", "my", "the", "on", "in"})


def search_capabilities(
    query: str,
    *,
    home: Path | None = None,
    limit: int = 6,
    user_id: str | None = None,
) -> dict[str, Any]:
    """Offline <25ms intent matcher returning concrete commands + live peer names."""
    root = _home_path(home)
    raw_tokens = [t.strip(".,?!\"'()[]{}:;").lower() for t in query.split() if t.strip()]
    deduped = list(dict.fromkeys(t for t in raw_tokens if t))
    tokens = [t for t in deduped if t not in _SEARCH_STOP_WORDS] or deduped
    live_peers = _live_peer_names(root, user_id=user_id)
    askable_peers = _live_peer_names(root, user_id=user_id, askable_only=True)

    scored: list[tuple[int, dict[str, Any]]] = []
    for entry in _CAPABILITY_INDEX:
        kws = set(entry["keywords"])
        cmd_words = set(_WORD_RE.findall(entry["command"].lower()))
        haystack_words = set(_WORD_RE.findall(f"{entry['command']} {entry['summary']}".lower()))
        score = 0
        for tok in tokens:
            if tok in kws:
                score += 4
            elif len(tok) >= 4 and any(
                len(kw) >= 4 and (tok.startswith(kw) or kw.startswith(tok)) for kw in kws
            ):
                score += 2
            if tok in haystack_words or (
                len(tok) >= 4 and any(w.startswith(tok) for w in haystack_words)
            ):
                score += 1
            if tok in cmd_words:
                score += 1
        # Boost peer commands when user names one of their actual paired peers
        if (
            any(tok in p.lower() for tok in tokens for p in live_peers)
            and "<peer>" in entry["command"]
        ):
            score += 6
        if score > 0:
            item = dict(entry)
            item.pop("keywords", None)
            example_peers = (
                askable_peers if entry["command"].startswith("syke ask ") else live_peers
            )
            if "<peer>" in item["command"] and example_peers:
                matched_peer = next(
                    (p for p in example_peers if any(tok in p.lower() for tok in tokens)),
                    example_peers[0],
                )
                item["example"] = item["command"].replace("<peer>", matched_peer)
            scored.append((score, item))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    matches = [item for _s, item in scored[:limit]]
    return {
        "schema": "syke.search.v1",
        "ok": True,
        "query": query,
        "live_peers": live_peers,
        "matches": matches,
        "tip": "Run `syke <command> --schema` for exact flags and `syke --json` for live state.",
    }
