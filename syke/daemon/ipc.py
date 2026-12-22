"""Local IPC bridge for daemon-served ask requests."""

from __future__ import annotations

import json
import logging
import os
import secrets
import socket
import socketserver
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from hashlib import sha1
from pathlib import Path
from tempfile import gettempdir
from typing import Any, Literal, cast

from syke.config import ASK_MAX_PARALLEL, ASK_TIMEOUT
from syke.llm.backends import AskEvent

logger = logging.getLogger(__name__)

IPC_PROTOCOL_VERSION = 1
IPC_DIR = Path(os.path.expanduser("~/.config/syke"))
IPC_LISTEN_BACKLOG = max(32, ASK_MAX_PARALLEL + 8 if ASK_MAX_PARALLEL > 0 else 64)
IPC_MAX_REQUEST_BYTES = 256 * 1024
IPC_HANDLER_TIMEOUT_S = 30.0
IPC_RESTRICTED_MAX_CONCURRENCY = 16
AskEventType = Literal["thinking", "text", "tool_call"]

SCOPE_PEER_READ = "peer_read"
SCOPE_PAGE_MANAGE = "page_manage"
SCOPE_RECORD_ADMIT = "record_admit"

AMBIENT_SANDBOX_SCOPES: frozenset[str] = frozenset(
    {SCOPE_PEER_READ, SCOPE_PAGE_MANAGE, SCOPE_RECORD_ADMIT}
)
REMOTE_READONLY_SCOPES: frozenset[str] = frozenset({SCOPE_PEER_READ})
OWN_DEVICE_REMOTE_SCOPES: frozenset[str] = frozenset(
    {SCOPE_PEER_READ, SCOPE_RECORD_ADMIT, SCOPE_PAGE_MANAGE}
)

SCOPE_ALLOWED_REQUEST_TYPES: dict[str, frozenset[str]] = {
    SCOPE_PEER_READ: frozenset(
        {
            "peer_list",
            "peer_ping",
            "peer_ask",
            "peer_jobs",
            "peer_job_get",
            "peer_notes",
            "peer_inspect",
            "memex_peer",
            "status_snapshot",
            "worker_spawn",
            "runtime_inspect",
            "runtime_propose",
        }
    ),
    SCOPE_PAGE_MANAGE: frozenset({"page_save", "page_list", "page_remove"}),
    SCOPE_RECORD_ADMIT: frozenset({"record_admit"}),
}

_SAFE_RUNTIME_PROPOSAL_KEYS = frozenset({"needs_api_key", "has_api_key", "requires_api_key"})
_SECRET_RUNTIME_PROPOSAL_MARKERS = (
    "api_key",
    "apikey",
    "token",
    "secret",
    "password",
    "passwd",
    "passphrase",
    "private_key",
    "authorization",
    "credential",
    "bearer",
    "cookie",
)


def _is_secret_runtime_field(key: str) -> bool:
    norm = str(key or "").strip().lower().replace("-", "_")
    if not norm or norm in _SAFE_RUNTIME_PROPOSAL_KEYS:
        return False
    return any(marker in norm for marker in _SECRET_RUNTIME_PROPOSAL_MARKERS)


def _strip_runtime_proposal_secrets(value: Any) -> Any:
    """Recursively strip any secret-like fields from runtime_propose IPC payloads."""
    if isinstance(value, dict):
        return {
            str(k): _strip_runtime_proposal_secrets(v)
            for k, v in value.items()
            if not _is_secret_runtime_field(str(k))
        }
    if isinstance(value, list):
        return [_strip_runtime_proposal_secrets(item) for item in value]
    return value


PRIVILEGED_ONLY_REQUEST_TYPES: frozenset[str] = frozenset(
    {"ask", "runtime_status", "net_poke", "share"}
)


@dataclass(frozen=True)
class ScopedIpcToken:
    """Unforgeable per-run capability token for the restricted daemon IPC socket."""

    token: str
    scopes: frozenset[str]
    hop_count: int = 0
    visited_pubkeys: tuple[str, ...] = ()
    worker_depth: int = 0
    remote_readonly: bool = False
    allow_runtime_propose: bool = False
    thread_id: str | None = None
    created_at: float = field(default_factory=time.time)

    def allows(self, request_type: str) -> bool:
        if request_type in PRIVILEGED_ONLY_REQUEST_TYPES:
            return False
        for scope in self.scopes:
            if request_type in SCOPE_ALLOWED_REQUEST_TYPES.get(scope, frozenset()):
                return True
        return False


class ScopedIpcRegistry:
    """Thread-safe registry issuing and revoking scoped tokens for sandboxed runs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tokens: dict[str, ScopedIpcToken] = {}

    def issue(
        self,
        *,
        scopes: Iterable[str],
        hop_count: int = 0,
        visited_pubkeys: Iterable[str] = (),
        worker_depth: int = 0,
        remote_readonly: bool | None = None,
        allow_runtime_propose: bool = False,
        thread_id: str | None = None,
    ) -> ScopedIpcToken:
        normalized_scopes = frozenset(str(s).strip() for s in scopes if str(s).strip())
        normalized_visited = tuple(
            dict.fromkeys(str(p).strip().lower() for p in visited_pubkeys if str(p).strip())
        )
        effective_remote_readonly = (
            bool(remote_readonly)
            if remote_readonly is not None
            else (normalized_scopes == REMOTE_READONLY_SCOPES)
        )
        normalized_thread_id = (
            thread_id.strip() if isinstance(thread_id, str) and thread_id.strip() else None
        )
        token_value = secrets.token_hex(32)
        entry = ScopedIpcToken(
            token=token_value,
            scopes=normalized_scopes,
            hop_count=max(0, int(hop_count)),
            visited_pubkeys=normalized_visited,
            worker_depth=max(0, int(worker_depth)),
            remote_readonly=effective_remote_readonly,
            allow_runtime_propose=bool(allow_runtime_propose),
            thread_id=normalized_thread_id,
        )
        with self._lock:
            self._tokens[token_value] = entry
        return entry

    def register(
        self,
        *,
        scopes: Iterable[str],
        hop_count: int = 0,
        visited_pubkeys: Iterable[str] = (),
        worker_depth: int = 0,
        remote_readonly: bool | None = None,
        allow_runtime_propose: bool = False,
        thread_id: str | None = None,
    ) -> str:
        """Issue and register a token, returning its raw hex string."""
        return self.issue(
            scopes=scopes,
            hop_count=hop_count,
            visited_pubkeys=visited_pubkeys,
            worker_depth=worker_depth,
            remote_readonly=remote_readonly,
            allow_runtime_propose=allow_runtime_propose,
            thread_id=thread_id,
        ).token

    def verify(self, token: str | None) -> ScopedIpcToken | None:
        if not isinstance(token, str) or not token:
            return None
        with self._lock:
            entry = self._tokens.get(token)
            if entry is not None and secrets.compare_digest(entry.token, token):
                return entry
            return None

    def revoke(self, token: str | None) -> bool:
        if not isinstance(token, str) or not token:
            return False
        with self._lock:
            return self._tokens.pop(token, None) is not None

    def clear(self) -> None:
        with self._lock:
            self._tokens.clear()

    def active_count(self) -> int:
        with self._lock:
            return len(self._tokens)


_ACTIVE_SCOPED_LOCK = threading.Lock()
_ACTIVE_SCOPED_REGISTRIES: dict[str, tuple[ScopedIpcRegistry, Path]] = {}


def set_active_scoped_registry(
    user_id: str,
    registry: ScopedIpcRegistry | None,
    ro_socket_path: Path | None = None,
) -> None:
    """Bind or clear the in-process daemon's active scoped IPC registry."""
    with _ACTIVE_SCOPED_LOCK:
        if registry is None or ro_socket_path is None:
            _ACTIVE_SCOPED_REGISTRIES.pop(user_id, None)
        else:
            _ACTIVE_SCOPED_REGISTRIES[user_id] = (registry, ro_socket_path)


def get_active_scoped_registry(
    user_id: str | None = None,
) -> tuple[ScopedIpcRegistry, Path] | None:
    """Return the active in-process scoped IPC registry and RO socket path, if any."""
    with _ACTIVE_SCOPED_LOCK:
        if user_id and user_id in _ACTIVE_SCOPED_REGISTRIES:
            return _ACTIVE_SCOPED_REGISTRIES[user_id]
        if len(_ACTIVE_SCOPED_REGISTRIES) == 1:
            return next(iter(_ACTIVE_SCOPED_REGISTRIES.values()))
        return None


def get_active_scoped_user_id() -> str | None:
    """Return the sole active in-process daemon user_id bound to a scoped registry, if any."""
    with _ACTIVE_SCOPED_LOCK:
        if len(_ACTIVE_SCOPED_REGISTRIES) == 1:
            return next(iter(_ACTIVE_SCOPED_REGISTRIES.keys()))
        return None


class DaemonIpcUnavailable(RuntimeError):
    """Raised when the local daemon IPC transport is not available."""


class DaemonIpcRemoteError(DaemonIpcUnavailable):
    """Raised when the daemon was reachable but rejected or failed the request.

    Subclasses ``DaemonIpcUnavailable`` so existing transport error handlers remain
    compatible, while callers can catch ``DaemonIpcRemoteError`` specifically to
    distinguish server-side validation/security rejections from a missing daemon.
    """

    def __init__(self, message: str, *, error_type: str | None = None) -> None:
        super().__init__(message)
        self.error_type = error_type


class DaemonIpcProtocolError(RuntimeError):
    """Raised when daemon IPC returns an invalid response."""


class _DaemonIpcClientDisconnected(RuntimeError):
    """Raised when the IPC client disconnects before the server finishes writing."""


def _unlink_socket(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.debug("Failed to remove daemon IPC socket %s", path, exc_info=True)


def _private_runtime_dir() -> Path:
    """Return a strict per-user runtime directory path (<= 96 bytes for AF_UNIX).

    Pure path computation only — never creates directories on disk so read-only
    inspect commands remain side-effect-free. Directory creation, ownership, and
    0700 mode enforcement happen in DaemonIpcServer.start().
    """
    sample_name = "d-0123456789ab.sock"
    xdg = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if xdg:
        candidate = Path(xdg) / "syke"
        if not candidate.is_symlink() and len(str(candidate / sample_name)) <= 96:
            return candidate

    home_run = Path.home() / ".syke" / "run"
    if len(str(home_run / sample_name)) <= 96:
        return home_run

    # Only when $HOME itself exceeds ~74 bytes (e.g. deep test sandboxes):
    # use a UID-scoped 0700 subdirectory — never a bare file in world-writable /tmp.
    uid = os.getuid() if hasattr(os, "getuid") else "user"
    return Path(gettempdir()) / f"syke-uid-{uid}"


def _safe_user_slug(user_id: str) -> str:
    safe_user = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in user_id)
    return safe_user.strip("_") or "default"


def socket_path_for_user(user_id: str) -> Path:
    safe_user = _safe_user_slug(user_id)
    preferred = IPC_DIR / f"daemon-{safe_user}.sock"
    if len(str(preferred)) <= 96:
        return preferred
    digest = sha1(str(preferred).encode("utf-8")).hexdigest()[:12]
    return _private_runtime_dir() / f"d-{digest}.sock"


def ro_socket_path_for_user(user_id: str) -> Path:
    """Return the restricted sandbox IPC socket path (token-scoped, non-privileged)."""
    safe_user = _safe_user_slug(user_id)
    preferred = IPC_DIR / f"daemon-{safe_user}-ro.sock"
    if len(str(preferred)) <= 96:
        return preferred
    digest = sha1(str(preferred).encode("utf-8")).hexdigest()[:12]
    return _private_runtime_dir() / f"r-{digest}.sock"


def _socket_is_reachable(socket_path: Path, *, timeout: float = 0.15) -> tuple[bool, str | None]:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(max(timeout, 0.05))
            sock.connect(str(socket_path))
        return True, None
    except OSError as exc:
        return False, str(exc)


def daemon_ipc_status(user_id: str) -> dict[str, object]:
    socket_path = socket_path_for_user(user_id)
    unix_supported = unix_ipc_supported()
    socket_present = socket_path.exists()
    reachable = False
    probe_error: str | None = None
    if unix_supported and socket_present:
        reachable, probe_error = _socket_is_reachable(socket_path)
    if not unix_supported:
        detail = "Unix domain sockets unavailable on this platform"
    elif not socket_present:
        detail = f"daemon IPC socket missing at {socket_path}; ask requires daemon IPC"
    elif reachable:
        detail = f"daemon IPC socket reachable at {socket_path}"
    else:
        detail = (
            f"daemon IPC socket unreachable at {socket_path}"
            + (f" ({probe_error})" if probe_error else "")
            + "; ask requires daemon IPC"
        )
    return {
        "ok": unix_supported and socket_present and reachable,
        "supported": unix_supported,
        "socket_present": socket_present,
        "reachable": reachable,
        "socket_path": str(socket_path),
        "detail": detail,
    }


def daemon_runtime_status(user_id: str, *, timeout: float = 1.5) -> dict[str, object]:
    """Fetch the daemon's current warm runtime binding over local IPC."""
    base = {
        "ok": False,
        "reachable": False,
        "alive": False,
        "busy": False,
        "provider": None,
        "model": None,
        "runtime_pid": None,
        "daemon_pid": None,
        "uptime_s": None,
        "binding_error": None,
        "detail": None,
    }
    if not unix_ipc_supported():
        return {
            **base,
            "detail": "Unix domain sockets unavailable on this platform",
        }

    socket_path = socket_path_for_user(user_id)
    if not socket_path.exists():
        return {
            **base,
            "detail": f"daemon IPC socket missing at {socket_path}",
        }

    request = {
        "protocol": IPC_PROTOCOL_VERSION,
        "type": "runtime_status",
        "user_id": user_id,
    }

    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(max(timeout, 0.1))
            sock.connect(str(socket_path))
            sock.sendall(_encode_message(request))
            with sock.makefile("r", encoding="utf-8") as reader:
                raw_line = reader.readline()
        if not raw_line:
            raise DaemonIpcProtocolError("Daemon IPC connection closed without runtime status")
        message = _decode_message(raw_line)
        message_type = message.get("type")
        if message_type == "error":
            error = message.get("error")
            detail = error if isinstance(error, str) and error else "daemon IPC error"
            return {
                **base,
                "reachable": True,
                "detail": detail,
            }
        if message_type != "runtime_status":
            raise DaemonIpcProtocolError(f"Unexpected daemon IPC message type: {message_type!r}")
        runtime = message.get("runtime")
        if not isinstance(runtime, dict):
            raise DaemonIpcProtocolError("Daemon IPC runtime status was not a JSON object")

        alive = bool(runtime.get("alive"))
        busy = bool(runtime.get("busy"))
        provider = runtime.get("provider") if isinstance(runtime.get("provider"), str) else None
        model = runtime.get("model") if isinstance(runtime.get("model"), str) else None
        binding_error = (
            runtime.get("binding_error") if isinstance(runtime.get("binding_error"), str) else None
        )
        detail = (
            f"{provider or '(unknown)'} / {model or '(unknown)'}"
            if alive
            else binding_error or "daemon reachable, but no warm runtime is active"
        )
        return {
            **base,
            "ok": alive,
            "reachable": True,
            "alive": alive,
            "busy": busy,
            "provider": provider,
            "model": model,
            "runtime_pid": runtime.get("pid"),
            "daemon_pid": message.get("daemon_pid"),
            "uptime_s": runtime.get("uptime_s"),
            "binding_error": binding_error,
            "detail": detail,
        }
    except (OSError, TimeoutError, DaemonIpcProtocolError) as exc:
        return {
            **base,
            "detail": str(exc),
        }


def _encode_message(payload: dict[str, Any]) -> bytes:
    return (json.dumps(payload, default=str) + "\n").encode("utf-8")


def _decode_message(raw_line: str) -> dict[str, Any]:
    try:
        payload = json.loads(raw_line)
    except json.JSONDecodeError as exc:
        raise DaemonIpcProtocolError(f"Invalid daemon IPC JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise DaemonIpcProtocolError("Daemon IPC response was not a JSON object")
    return payload


if hasattr(socketserver, "UnixStreamServer"):

    class _ThreadingUnixStreamServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True
        request_queue_size = IPC_LISTEN_BACKLOG

else:
    _ThreadingUnixStreamServer = None  # type: ignore[assignment,misc]


def unix_ipc_supported() -> bool:
    """Return True only when both AF_UNIX sockets and UnixStreamServer are available."""
    return hasattr(socket, "AF_UNIX") and _ThreadingUnixStreamServer is not None


def poke_daemon_net(user_id: str, *, timeout: float = 0.5) -> bool:
    """Best-effort UDS wakeup telling the running daemon's SykeNetRuntime to drain/reconnect."""
    if not unix_ipc_supported():
        return False
    socket_path = socket_path_for_user(user_id)
    if not socket_path.exists():
        return False
    request = {
        "protocol": IPC_PROTOCOL_VERSION,
        "type": "net_poke",
        "user_id": user_id,
    }
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(max(timeout, 0.1))
            sock.connect(str(socket_path))
            sock.sendall(_encode_message(request))
            with sock.makefile("r", encoding="utf-8") as reader:
                raw_line = reader.readline()
        if not raw_line:
            return False
        msg = _decode_message(raw_line)
        return msg.get("type") == "net_poke_ack"
    except (OSError, TimeoutError, DaemonIpcProtocolError):
        return False


def _resolve_ipc_endpoint(
    user_id: str,
    *,
    socket_path: Path | None = None,
    ipc_token: str | None = None,
) -> tuple[Path, str | None]:
    """Resolve target UDS path and optional scoped token (env-aware for sandboxes)."""
    token = (
        ipc_token
        if ipc_token is not None
        else (os.environ.get("SYKE_IPC_TOKEN", "").strip() or None)
    )
    if socket_path is not None:
        return socket_path, token
    env_ro = os.environ.get("SYKE_DAEMON_RO_SOCKET", "").strip()
    if env_ro:
        return Path(env_ro), token
    if token:
        return ro_socket_path_for_user(user_id), token
    priv = socket_path_for_user(user_id)
    if priv.exists():
        return priv, None
    ro = ro_socket_path_for_user(user_id)
    if ro.exists():
        return ro, None
    return priv, None


def _send_scoped_ipc_request(
    user_id: str,
    payload: dict[str, Any],
    *,
    expected_type: str,
    timeout: float,
    socket_path: Path | None = None,
    ipc_token: str | None = None,
    allow_peer_error: bool = False,
) -> dict[str, Any]:
    if not unix_ipc_supported():
        raise DaemonIpcUnavailable("Unix domain sockets are unavailable on this platform")
    resolved_path, token = _resolve_ipc_endpoint(
        user_id,
        socket_path=socket_path,
        ipc_token=ipc_token,
    )
    if not resolved_path.exists():
        raise DaemonIpcUnavailable(f"Daemon IPC socket not found at {resolved_path}")
    request: dict[str, Any] = {
        "protocol": IPC_PROTOCOL_VERSION,
        "user_id": user_id,
        **payload,
    }
    if token:
        request["ipc_token"] = token
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(max(float(timeout), 0.5))
            sock.connect(str(resolved_path))
            sock.sendall(_encode_message(request))
            with sock.makefile("r", encoding="utf-8") as reader:
                raw_line = reader.readline()
        if not raw_line:
            raise DaemonIpcProtocolError(
                f"Daemon IPC connection closed without {expected_type} response"
            )
        msg = _decode_message(raw_line)
        if allow_peer_error and msg.get("type") == "peer_error":
            return {"_peer_error": msg.get("peer_error") or {}}
        if msg.get("type") == "error":
            raw_error_type = msg.get("error_type")
            raise DaemonIpcRemoteError(
                str(msg.get("error") or f"daemon {expected_type} failed"),
                error_type=raw_error_type if isinstance(raw_error_type, str) else None,
            )
        if msg.get("type") != expected_type:
            raise DaemonIpcProtocolError(f"Unexpected daemon IPC response: {msg.get('type')!r}")
        return msg
    except (OSError, TimeoutError) as exc:
        raise DaemonIpcUnavailable(str(exc)) from exc


def daemon_peer_list(user_id: str, *, timeout: float = 3.0) -> dict[str, Any]:
    """Fetch paired peer list through the local daemon UDS (safe from sandboxes)."""
    msg = _send_scoped_ipc_request(
        user_id,
        {"type": "peer_list"},
        expected_type="peer_list",
        timeout=timeout,
    )
    data = msg.get("data")
    if not isinstance(data, dict):
        raise DaemonIpcProtocolError("Invalid peer_list payload from daemon IPC")
    return data


def daemon_peer_ping(
    user_id: str,
    *,
    peer_needle: str | None = None,
    timeout_s: float = 3.0,
) -> list[dict[str, Any]]:
    """Ping paired peers through the local daemon UDS (safe from sandboxes)."""
    msg = _send_scoped_ipc_request(
        user_id,
        {
            "type": "peer_ping",
            "peer_needle": peer_needle,
            "timeout_s": float(timeout_s),
        },
        expected_type="peer_ping",
        timeout=max(float(timeout_s) + 5.0, 5.0),
        allow_peer_error=True,
    )
    if "_peer_error" in msg:
        return [{"_peer_error": msg["_peer_error"]}]
    results = msg.get("results")
    if not isinstance(results, list):
        raise DaemonIpcProtocolError("Invalid peer_ping payload from daemon IPC")
    return results


def daemon_peer_ask(
    user_id: str,
    *,
    peer_needle: str,
    question: str,
    wait_s: float = 120.0,
    ack_timeout_s: float = 8.0,
    queue_if_asleep: bool = True,
    ttl_s: int = 3600,
    hop_count: int = 0,
    visited_pubkeys: list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    """Delegate a bounded read-only own-device peer ask over the local daemon UDS."""
    msg = _send_scoped_ipc_request(
        user_id,
        {
            "type": "peer_ask",
            "peer_needle": peer_needle,
            "question": question,
            "wait_s": float(wait_s),
            "ack_timeout_s": float(ack_timeout_s),
            "queue_if_asleep": bool(queue_if_asleep),
            "ttl_s": int(ttl_s),
            "hop_count": int(hop_count),
            "visited_pubkeys": [str(p).strip().lower() for p in visited_pubkeys if str(p).strip()],
        },
        expected_type="peer_ask",
        timeout=max(float(wait_s) + 15.0, 20.0),
        allow_peer_error=True,
    )
    if "_peer_error" in msg:
        return msg
    job = msg.get("job")
    if not isinstance(job, dict):
        raise DaemonIpcProtocolError("Invalid peer_ask job payload from daemon IPC")
    return job


def daemon_peer_jobs(
    user_id: str,
    *,
    limit: int = 20,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """List outbound remote ask jobs through the local daemon UDS."""
    msg = _send_scoped_ipc_request(
        user_id,
        {
            "type": "peer_jobs",
            "limit": int(limit),
        },
        expected_type="peer_jobs",
        timeout=timeout,
        allow_peer_error=True,
    )
    if "_peer_error" in msg:
        return msg
    data = msg.get("data")
    if not isinstance(data, dict):
        raise DaemonIpcProtocolError("Invalid peer_jobs payload from daemon IPC")
    return data


def daemon_peer_job_get(
    user_id: str,
    *,
    job_id: str,
    wait_s: float = 0.0,
) -> dict[str, Any]:
    """Fetch or wait for a specific outbound remote ask job through the local daemon UDS."""
    msg = _send_scoped_ipc_request(
        user_id,
        {
            "type": "peer_job_get",
            "job_id": job_id,
            "wait_s": float(wait_s),
        },
        expected_type="peer_job_get",
        timeout=max(float(wait_s) + 15.0, 15.0),
        allow_peer_error=True,
    )
    if "_peer_error" in msg:
        return msg
    job = msg.get("job")
    if not isinstance(job, dict):
        raise DaemonIpcProtocolError("Invalid peer_job_get payload from daemon IPC")
    return job


def daemon_peer_notes(
    user_id: str,
    *,
    peer_needle: str | None = None,
    limit: int = 20,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """Read cached peer notes through the local daemon UDS."""
    msg = _send_scoped_ipc_request(
        user_id,
        {
            "type": "peer_notes",
            "peer_needle": peer_needle,
            "limit": int(limit),
        },
        expected_type="peer_notes",
        timeout=timeout,
        allow_peer_error=True,
    )
    if "_peer_error" in msg:
        return msg
    data = msg.get("data")
    if not isinstance(data, dict):
        raise DaemonIpcProtocolError("Invalid peer_notes payload from daemon IPC")
    return data


def daemon_peer_inspect(
    user_id: str,
    *,
    peer_needle: str,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """Inspect a paired peer's capabilities and notes through the local daemon UDS."""
    msg = _send_scoped_ipc_request(
        user_id,
        {
            "type": "peer_inspect",
            "peer_needle": peer_needle,
        },
        expected_type="peer_inspect",
        timeout=timeout,
        allow_peer_error=True,
    )
    if "_peer_error" in msg:
        return msg
    data = msg.get("data")
    if not isinstance(data, dict):
        raise DaemonIpcProtocolError("Invalid peer_inspect payload from daemon IPC")
    return data


def daemon_memex_peer(
    user_id: str,
    *,
    peer_needle: str,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """Fetch a sibling peer's cached memex view through the local daemon UDS."""
    msg = _send_scoped_ipc_request(
        user_id,
        {
            "type": "memex_peer",
            "peer_needle": peer_needle,
        },
        expected_type="memex_peer",
        timeout=timeout,
        allow_peer_error=True,
    )
    if "_peer_error" in msg:
        return msg
    data = msg.get("data")
    if not isinstance(data, dict):
        raise DaemonIpcProtocolError("Invalid memex_peer payload from daemon IPC")
    return data


def daemon_status_snapshot(
    user_id: str,
    *,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """Fetch key-free orientation/status snapshot through the local daemon UDS."""
    msg = _send_scoped_ipc_request(
        user_id,
        {"type": "status_snapshot"},
        expected_type="status_snapshot",
        timeout=timeout,
    )
    data = msg.get("data")
    if not isinstance(data, dict):
        raise DaemonIpcProtocolError("Invalid status_snapshot payload from daemon IPC")
    return data


def daemon_page_save(
    user_id: str,
    *,
    path: str,
    title: str | None = None,
    ttl_days: int | None = None,
    no_fonts: bool = False,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Save an in-place HTML page via daemon IPC (strictly key-free #page=<id> only)."""
    msg = _send_scoped_ipc_request(
        user_id,
        {
            "type": "page_save",
            "path": path,
            "title": title,
            "ttl_days": ttl_days,
            "no_fonts": bool(no_fonts),
        },
        expected_type="page_save",
        timeout=timeout,
    )
    data = msg.get("data")
    if not isinstance(data, dict):
        raise DaemonIpcProtocolError("Invalid page_save payload from daemon IPC")
    return data


def daemon_page_list(
    user_id: str,
    *,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """List saved local + synced pages (keys omitted) via daemon IPC."""
    msg = _send_scoped_ipc_request(
        user_id,
        {"type": "page_list"},
        expected_type="page_list",
        timeout=timeout,
    )
    data = msg.get("data")
    if not isinstance(data, dict):
        raise DaemonIpcProtocolError("Invalid page_list payload from daemon IPC")
    return data


def daemon_page_remove(
    user_id: str,
    *,
    page_id: str,
    delete_remote: bool = False,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Remove a saved page across devices via daemon IPC."""
    msg = _send_scoped_ipc_request(
        user_id,
        {
            "type": "page_remove",
            "page_id": page_id,
            "delete_remote": bool(delete_remote),
        },
        expected_type="page_remove",
        timeout=timeout,
    )
    data = msg.get("data")
    if not isinstance(data, dict):
        raise DaemonIpcProtocolError("Invalid page_remove payload from daemon IPC")
    return data


def daemon_record_admit(
    user_id: str,
    *,
    text: str,
    share: bool = False,
    topic: str = "record",
    space_id: str | None = None,
    local_only: bool = False,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Admit a durable record into protected host control/records via daemon IPC."""
    msg = _send_scoped_ipc_request(
        user_id,
        {
            "type": "record_admit",
            "text": text,
            "share": bool(share),
            "topic": topic,
            "space_id": space_id,
            "local_only": bool(local_only),
        },
        expected_type="record_admit",
        timeout=timeout,
    )
    data = msg.get("data")
    if not isinstance(data, dict):
        raise DaemonIpcProtocolError("Invalid record_admit payload from daemon IPC")
    return data


def _serialize_peer_error(peer_exc: Exception) -> dict[str, Any] | None:
    if not (hasattr(peer_exc, "code") and hasattr(peer_exc, "exit_code")):
        return None
    return {
        "code": str(getattr(peer_exc, "code", "ERROR")),
        "message": str(peer_exc),
        "exit_code": int(getattr(peer_exc, "exit_code", 1)),
        "allowed_values": getattr(peer_exc, "allowed_values", None),
        "do_not_do": getattr(peer_exc, "do_not_do", None),
        "recovery_hint": getattr(peer_exc, "recovery_hint", None),
        "corrected_command": getattr(peer_exc, "corrected_command", None),
    }


class DaemonIpcServer:
    """Simple JSONL-over-UDS server for warm-runtime asks and token-scoped sandbox IPC."""

    def __init__(
        self,
        user_id: str,
        ask_handler: Callable[
            [str, str, Callable[[AskEvent], None] | None],
            tuple[str, dict[str, object]],
        ]
        | None = None,
        runtime_status_handler: Callable[[], dict[str, Any]] | None = None,
        net_poke_handler: Callable[[], dict[str, Any]] | None = None,
        peer_list_handler: Callable[[], dict[str, Any]] | None = None,
        peer_ping_handler: Callable[[str | None, float], list[dict[str, Any]]] | None = None,
        peer_ask_handler: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        *,
        allow_privileged: bool = True,
        socket_path: Path | None = None,
        token_registry: ScopedIpcRegistry | None = None,
        peer_jobs_handler: Callable[[int], dict[str, Any]] | None = None,
        peer_job_get_handler: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        peer_notes_handler: Callable[[str | None, int], dict[str, Any]] | None = None,
        peer_inspect_handler: Callable[[str], dict[str, Any]] | None = None,
        memex_peer_handler: Callable[[str], dict[str, Any]] | None = None,
        status_snapshot_handler: Callable[[], dict[str, Any]] | None = None,
        page_save_handler: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        page_list_handler: Callable[[], dict[str, Any]] | None = None,
        page_remove_handler: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        record_admit_handler: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        worker_spawn_handler: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        runtime_inspect_handler: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        runtime_propose_handler: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        max_restricted_concurrency: int = IPC_RESTRICTED_MAX_CONCURRENCY,
    ):
        self.user_id = user_id
        self.allow_privileged = bool(allow_privileged)
        self.token_registry = token_registry if token_registry is not None else ScopedIpcRegistry()
        self.ask_handler = ask_handler
        self.runtime_status_handler = runtime_status_handler
        self.net_poke_handler = net_poke_handler
        self.peer_list_handler = peer_list_handler
        self.peer_ping_handler = peer_ping_handler
        self.peer_ask_handler = peer_ask_handler
        self.peer_jobs_handler = peer_jobs_handler
        self.peer_job_get_handler = peer_job_get_handler
        self.peer_notes_handler = peer_notes_handler
        self.peer_inspect_handler = peer_inspect_handler
        self.memex_peer_handler = memex_peer_handler
        self.status_snapshot_handler = status_snapshot_handler
        self.page_save_handler = page_save_handler
        self.page_list_handler = page_list_handler
        self.page_remove_handler = page_remove_handler
        self.record_admit_handler = record_admit_handler
        self.worker_spawn_handler = worker_spawn_handler
        self.runtime_inspect_handler = runtime_inspect_handler
        self.runtime_propose_handler = runtime_propose_handler
        self._restricted_concurrency: threading.Semaphore | None = (
            threading.Semaphore(max(1, int(max_restricted_concurrency)))
            if not self.allow_privileged
            else None
        )
        self.socket_path = (
            socket_path
            if socket_path is not None
            else (
                socket_path_for_user(user_id)
                if self.allow_privileged
                else ro_socket_path_for_user(user_id)
            )
        )
        self._server: _ThreadingUnixStreamServer | None = None
        self._thread: threading.Thread | None = None
        # Track in-flight handlers so stop() can drain gracefully.
        self._active_handlers = 0
        self._handler_lock = threading.Lock()
        self._handlers_done = threading.Event()
        self._handlers_done.set()  # no active handlers at start

    @property
    def enabled(self) -> bool:
        return unix_ipc_supported()

    def start(self) -> bool:
        if not self.enabled:
            logger.info("Daemon IPC disabled: Unix domain sockets are unavailable")
            return False

        outer = self

        class Handler(socketserver.StreamRequestHandler):
            def _send(self, payload: dict[str, Any]) -> None:
                try:
                    self.wfile.write(_encode_message(payload))
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                    raise _DaemonIpcClientDisconnected("daemon IPC client disconnected") from exc

            def _send_if_peer_error(self, exc: Exception) -> bool:
                serialized = _serialize_peer_error(exc)
                if serialized is None:
                    return False
                self._send(
                    {
                        "type": "peer_error",
                        "peer_error": serialized,
                        "daemon_pid": os.getpid(),
                    }
                )
                return True

            def handle(self) -> None:
                sem = outer._restricted_concurrency
                if sem is not None and not sem.acquire(blocking=False):
                    try:
                        # Briefly drain a normal client's request line so sendall() does not hit
                        # EPIPE before the client reads the structured concurrency-limit error.
                        self.request.settimeout(0.1)
                        try:
                            self.rfile.readline(4096)
                        except (TimeoutError, OSError):
                            pass
                        self._send(
                            {
                                "type": "error",
                                "error": "Restricted daemon IPC concurrency limit exceeded",
                                "error_type": "ResourceExhausted",
                                "daemon_pid": os.getpid(),
                            }
                        )
                    except (_DaemonIpcClientDisconnected, OSError):
                        pass
                    return
                try:
                    try:
                        self.request.settimeout(IPC_HANDLER_TIMEOUT_S)
                        raw_request = self.rfile.readline(IPC_MAX_REQUEST_BYTES + 1)
                    except (TimeoutError, OSError):
                        return
                    if not raw_request:
                        return
                    if len(raw_request) > IPC_MAX_REQUEST_BYTES or not raw_request.endswith(b"\n"):
                        try:
                            self._send(
                                {
                                    "type": "error",
                                    "error": (
                                        f"Daemon IPC request exceeded {IPC_MAX_REQUEST_BYTES}"
                                        " bytes or was not newline-terminated"
                                    ),
                                    "error_type": "DaemonIpcProtocolError",
                                    "daemon_pid": os.getpid(),
                                }
                            )
                        except _DaemonIpcClientDisconnected:
                            pass
                        return

                    with outer._handler_lock:
                        outer._active_handlers += 1
                        outer._handlers_done.clear()
                    try:
                        self._handle_request(raw_request)
                    finally:
                        with outer._handler_lock:
                            outer._active_handlers -= 1
                            if outer._active_handlers == 0:
                                outer._handlers_done.set()
                finally:
                    if sem is not None:
                        sem.release()

            def _handle_request(self, raw_request: bytes) -> None:
                try:
                    request = _decode_message(raw_request.decode("utf-8"))
                    if request.get("protocol") != IPC_PROTOCOL_VERSION:
                        raise DaemonIpcProtocolError(
                            f"Unsupported daemon IPC protocol: {request.get('protocol')!r}"
                        )

                    request_user = request.get("user_id")
                    if request_user != outer.user_id:
                        raise DaemonIpcProtocolError(
                            f"Daemon IPC user mismatch: {request_user!r} != {outer.user_id!r}"
                        )
                    request_type = request.get("type")
                    if not isinstance(request_type, str) or not request_type:
                        raise DaemonIpcProtocolError("Missing daemon IPC request type")

                    token_entry: ScopedIpcToken | None = None
                    if not outer.allow_privileged:
                        if request_type in PRIVILEGED_ONLY_REQUEST_TYPES:
                            raise PermissionError(
                                f"Request type {request_type!r} is forbidden on restricted "
                                "daemon IPC socket"
                            )
                        raw_token = request.get("ipc_token")
                        token_entry = outer.token_registry.verify(
                            raw_token if isinstance(raw_token, str) else None
                        )
                        if token_entry is None:
                            raise PermissionError(
                                "Restricted daemon IPC requires a valid ipc_token"
                            )
                        if not token_entry.allows(request_type):
                            raise PermissionError(
                                f"IPC token lacks required scope for {request_type!r}"
                            )

                    if request_type == "share":
                        raise PermissionError("External share is forbidden over daemon IPC")

                    if request_type == "runtime_status":
                        if outer.runtime_status_handler is None:
                            raise DaemonIpcProtocolError(
                                "Daemon IPC runtime status is not available"
                            )
                        runtime = outer.runtime_status_handler()
                        if not isinstance(runtime, dict):
                            raise DaemonIpcProtocolError(
                                "Daemon IPC runtime status handler returned invalid data"
                            )
                        self._send(
                            {
                                "type": "runtime_status",
                                "runtime": runtime,
                                "daemon_pid": os.getpid(),
                            }
                        )
                        return
                    if request_type == "net_poke":
                        net_status = (
                            outer.net_poke_handler()
                            if outer.net_poke_handler is not None
                            else {"ok": False}
                        )
                        self._send(
                            {
                                "type": "net_poke_ack",
                                "net": net_status,
                                "daemon_pid": os.getpid(),
                            }
                        )
                        return
                    if request_type == "peer_list":
                        if outer.peer_list_handler is None:
                            raise DaemonIpcProtocolError("Daemon IPC peer_list is not available")
                        self._send(
                            {
                                "type": "peer_list",
                                "data": outer.peer_list_handler(),
                                "daemon_pid": os.getpid(),
                            }
                        )
                        return
                    if request_type == "peer_ping":
                        if outer.peer_ping_handler is None:
                            raise DaemonIpcProtocolError("Daemon IPC peer_ping is not available")
                        needle = request.get("peer_needle")
                        raw_timeout = request.get("timeout_s")
                        timeout_s = 3.0 if raw_timeout is None else float(raw_timeout)
                        try:
                            results = outer.peer_ping_handler(
                                str(needle) if isinstance(needle, str) and needle else None,
                                timeout_s,
                            )
                        except Exception as peer_exc:
                            if self._send_if_peer_error(peer_exc):
                                return
                            raise
                        self._send(
                            {
                                "type": "peer_ping",
                                "results": results,
                                "daemon_pid": os.getpid(),
                            }
                        )
                        return
                    if request_type == "peer_ask":
                        if outer.peer_ask_handler is None:
                            raise DaemonIpcProtocolError("Daemon IPC peer_ask is not available")
                        effective_request = request
                        if not outer.allow_privileged:
                            assert token_entry is not None
                            raw_hop = request.get("hop_count")
                            try:
                                caller_hop = 0 if raw_hop is None else max(0, int(raw_hop))
                            except (TypeError, ValueError):
                                caller_hop = 0
                            enforced_hop = max(caller_hop, token_entry.hop_count)
                            raw_visited = request.get("visited_pubkeys")
                            caller_visited = (
                                [str(p).strip().lower() for p in raw_visited if str(p).strip()]
                                if isinstance(raw_visited, list)
                                else []
                            )
                            enforced_visited = list(
                                dict.fromkeys([*token_entry.visited_pubkeys, *caller_visited])
                            )
                            effective_request = {
                                **request,
                                "hop_count": enforced_hop,
                                "visited_pubkeys": enforced_visited,
                            }
                        try:
                            job = outer.peer_ask_handler(effective_request)
                        except Exception as peer_exc:
                            if self._send_if_peer_error(peer_exc):
                                return
                            raise
                        self._send(
                            {
                                "type": "peer_ask",
                                "job": job,
                                "daemon_pid": os.getpid(),
                            }
                        )
                        return
                    if request_type == "peer_jobs":
                        if outer.peer_jobs_handler is None:
                            raise DaemonIpcProtocolError("Daemon IPC peer_jobs is not available")
                        raw_limit = request.get("limit")
                        try:
                            limit = 20 if raw_limit is None else int(raw_limit)
                        except (TypeError, ValueError):
                            limit = 20
                        try:
                            data = outer.peer_jobs_handler(limit)
                        except Exception as peer_exc:
                            if self._send_if_peer_error(peer_exc):
                                return
                            raise
                        self._send(
                            {
                                "type": "peer_jobs",
                                "data": data,
                                "daemon_pid": os.getpid(),
                            }
                        )
                        return
                    if request_type == "peer_job_get":
                        if outer.peer_job_get_handler is None:
                            raise DaemonIpcProtocolError("Daemon IPC peer_job_get is not available")
                        job_id = str(request.get("job_id") or "").strip()
                        if not job_id:
                            raise DaemonIpcProtocolError("Missing job_id in peer_job_get request")
                        raw_wait = request.get("wait_s")
                        wait_s = 0.0 if raw_wait is None else float(raw_wait)
                        try:
                            job = outer.peer_job_get_handler(
                                {**request, "job_id": job_id, "wait_s": wait_s}
                            )
                        except Exception as peer_exc:
                            if self._send_if_peer_error(peer_exc):
                                return
                            raise
                        self._send(
                            {
                                "type": "peer_job_get",
                                "job": job,
                                "daemon_pid": os.getpid(),
                            }
                        )
                        return
                    if request_type == "peer_notes":
                        if outer.peer_notes_handler is None:
                            raise DaemonIpcProtocolError("Daemon IPC peer_notes is not available")
                        needle = request.get("peer_needle")
                        raw_limit = request.get("limit")
                        try:
                            limit = 20 if raw_limit is None else int(raw_limit)
                        except (TypeError, ValueError):
                            limit = 20
                        try:
                            data = outer.peer_notes_handler(
                                str(needle) if isinstance(needle, str) and needle else None,
                                limit,
                            )
                        except Exception as peer_exc:
                            if self._send_if_peer_error(peer_exc):
                                return
                            raise
                        self._send(
                            {
                                "type": "peer_notes",
                                "data": data,
                                "daemon_pid": os.getpid(),
                            }
                        )
                        return
                    if request_type == "peer_inspect":
                        if outer.peer_inspect_handler is None:
                            raise DaemonIpcProtocolError("Daemon IPC peer_inspect is not available")
                        needle = str(request.get("peer_needle") or "").strip()
                        if not needle:
                            raise DaemonIpcProtocolError(
                                "Missing peer_needle in peer_inspect request"
                            )
                        try:
                            data = outer.peer_inspect_handler(needle)
                        except Exception as peer_exc:
                            if self._send_if_peer_error(peer_exc):
                                return
                            raise
                        self._send(
                            {
                                "type": "peer_inspect",
                                "data": data,
                                "daemon_pid": os.getpid(),
                            }
                        )
                        return
                    if request_type == "memex_peer":
                        if outer.memex_peer_handler is None:
                            raise DaemonIpcProtocolError("Daemon IPC memex_peer is not available")
                        needle = str(request.get("peer_needle") or "").strip()
                        if not needle:
                            raise DaemonIpcProtocolError(
                                "Missing peer_needle in memex_peer request"
                            )
                        try:
                            data = outer.memex_peer_handler(needle)
                        except Exception as peer_exc:
                            if self._send_if_peer_error(peer_exc):
                                return
                            raise
                        self._send(
                            {
                                "type": "memex_peer",
                                "data": data,
                                "daemon_pid": os.getpid(),
                            }
                        )
                        return
                    if request_type == "status_snapshot":
                        if outer.status_snapshot_handler is None:
                            raise DaemonIpcProtocolError(
                                "Daemon IPC status_snapshot is not available"
                            )
                        self._send(
                            {
                                "type": "status_snapshot",
                                "data": outer.status_snapshot_handler(),
                                "daemon_pid": os.getpid(),
                            }
                        )
                        return
                    if request_type == "page_save":
                        if (
                            request.get("direct_key")
                            or request.get("public")
                            or request.get("share")
                        ):
                            raise PermissionError(
                                "page_save over daemon IPC allows key-free #page=<id> links only; "
                                "direct_key and external share are forbidden"
                            )
                        if outer.page_save_handler is None:
                            raise DaemonIpcProtocolError("Daemon IPC page_save is not available")
                        safe_req = {k: v for k, v in request.items() if not str(k).startswith("_")}
                        safe_req["_restricted"] = not outer.allow_privileged
                        if not outer.allow_privileged and token_entry is not None:
                            safe_req["_token_remote_readonly"] = bool(
                                token_entry.remote_readonly
                                or token_entry.scopes == REMOTE_READONLY_SCOPES
                            )
                        data = outer.page_save_handler(safe_req)
                        if isinstance(data, dict):
                            # Defense in depth: never return raw unlock keys over IPC.
                            data = {
                                k: v
                                for k, v in data.items()
                                if k not in {"key_b64url", "direct_key_url"}
                            }
                        self._send(
                            {
                                "type": "page_save",
                                "data": data,
                                "daemon_pid": os.getpid(),
                            }
                        )
                        return
                    if request_type == "page_list":
                        if outer.page_list_handler is None:
                            raise DaemonIpcProtocolError("Daemon IPC page_list is not available")
                        self._send(
                            {
                                "type": "page_list",
                                "data": outer.page_list_handler(),
                                "daemon_pid": os.getpid(),
                            }
                        )
                        return
                    if request_type == "page_remove":
                        if not outer.allow_privileged and bool(request.get("delete_remote", False)):
                            raise PermissionError(
                                "page_remove with delete_remote=True is forbidden on restricted "
                                "daemon IPC socket"
                            )
                        if outer.page_remove_handler is None:
                            raise DaemonIpcProtocolError("Daemon IPC page_remove is not available")
                        safe_req = {k: v for k, v in request.items() if k != "_restricted"}
                        safe_req["_restricted"] = not outer.allow_privileged
                        self._send(
                            {
                                "type": "page_remove",
                                "data": outer.page_remove_handler(safe_req),
                                "daemon_pid": os.getpid(),
                            }
                        )
                        return
                    if request_type == "record_admit":
                        if not outer.allow_privileged and bool(request.get("share", False)):
                            raise PermissionError(
                                "record_admit with share=True is forbidden on restricted "
                                "daemon IPC socket"
                            )
                        if outer.record_admit_handler is None:
                            raise DaemonIpcProtocolError("Daemon IPC record_admit is not available")
                        safe_req = {k: v for k, v in request.items() if not str(k).startswith("_")}
                        safe_req["_restricted"] = not outer.allow_privileged
                        if not outer.allow_privileged and token_entry is not None:
                            safe_req["_token_remote_readonly"] = bool(
                                token_entry.remote_readonly
                                or token_entry.scopes == REMOTE_READONLY_SCOPES
                            )
                        self._send(
                            {
                                "type": "record_admit",
                                "data": outer.record_admit_handler(safe_req),
                                "daemon_pid": os.getpid(),
                            }
                        )
                        return
                    if request_type == "worker_spawn":
                        if outer.worker_spawn_handler is None:
                            raise DaemonIpcProtocolError("Daemon IPC worker_spawn is not available")
                        safe_req = {k: v for k, v in request.items() if not str(k).startswith("_")}
                        safe_req["_restricted"] = not outer.allow_privileged
                        if not outer.allow_privileged:
                            assert token_entry is not None
                            raw_hop = request.get("hop_count")
                            try:
                                caller_hop = 0 if raw_hop is None else max(0, int(raw_hop))
                            except (TypeError, ValueError):
                                caller_hop = 0
                            safe_req["hop_count"] = max(caller_hop, token_entry.hop_count)
                            raw_visited = request.get("visited_pubkeys")
                            caller_visited = (
                                [str(p).strip().lower() for p in raw_visited if str(p).strip()]
                                if isinstance(raw_visited, list)
                                else []
                            )
                            safe_req["visited_pubkeys"] = list(
                                dict.fromkeys([*token_entry.visited_pubkeys, *caller_visited])
                            )
                            # Inject server-verified token metadata (never trusted from caller).
                            safe_req["_token_worker_depth"] = int(token_entry.worker_depth)
                            safe_req["_token_remote_readonly"] = bool(
                                token_entry.remote_readonly
                                or token_entry.scopes == REMOTE_READONLY_SCOPES
                            )
                            safe_req["_token_scopes"] = tuple(sorted(token_entry.scopes))
                            safe_req.pop("worker_depth", None)
                            safe_req.pop("parent_session_file", None)
                        self._send(
                            {
                                "type": "worker_spawn",
                                "data": outer.worker_spawn_handler(safe_req),
                                "daemon_pid": os.getpid(),
                            }
                        )
                        return
                    if request_type == "runtime_inspect":
                        if outer.runtime_inspect_handler is None:
                            raise DaemonIpcProtocolError(
                                "Daemon IPC runtime_inspect is not available"
                            )
                        safe_req = {
                            k: v
                            for k, v in request.items()
                            if not str(k).startswith("_") and k != "ipc_token"
                        }
                        safe_req["_restricted"] = not outer.allow_privileged
                        if not outer.allow_privileged:
                            assert token_entry is not None
                            safe_req["_remote_readonly"] = bool(
                                token_entry.remote_readonly
                                or token_entry.scopes == REMOTE_READONLY_SCOPES
                            )
                        else:
                            safe_req["_remote_readonly"] = False
                        self._send(
                            {
                                "type": "runtime_inspect",
                                "data": outer.runtime_inspect_handler(safe_req),
                                "daemon_pid": os.getpid(),
                            }
                        )
                        return
                    if request_type == "runtime_propose":
                        if outer.runtime_propose_handler is None:
                            raise DaemonIpcProtocolError(
                                "Daemon IPC runtime_propose is not available"
                            )
                        if not outer.allow_privileged:
                            assert token_entry is not None
                            if token_entry.worker_depth >= 1:
                                raise PermissionError(
                                    "Background workers are forbidden from creating runtime "
                                    "control proposals"
                                )
                            if token_entry.allow_runtime_propose is not True:
                                raise PermissionError(
                                    "runtime_propose is only permitted in interactive chat threads"
                                )
                            if token_entry.hop_count > 1:
                                raise PermissionError(
                                    "runtime_propose is only permitted within 1 hop"
                                )
                            bound_thread_id = (
                                token_entry.thread_id.strip()
                                if isinstance(token_entry.thread_id, str)
                                else ""
                            )
                            if not bound_thread_id:
                                raise PermissionError(
                                    "runtime_propose is only permitted in interactive chat threads"
                                )
                        raw_clean = {
                            k: v
                            for k, v in request.items()
                            if not str(k).startswith("_") and k != "ipc_token"
                        }
                        safe_req = _strip_runtime_proposal_secrets(raw_clean)
                        safe_req["_restricted"] = not outer.allow_privileged
                        if not outer.allow_privileged:
                            assert token_entry is not None
                            # Always enforce server-bound thread_id, remote flag, depth, and hop.
                            safe_req["thread_id"] = str(token_entry.thread_id or "").strip()
                            safe_req["_remote_readonly"] = bool(
                                token_entry.remote_readonly
                                or token_entry.scopes == REMOTE_READONLY_SCOPES
                            )
                            safe_req["_token_worker_depth"] = int(token_entry.worker_depth)
                            safe_req["_token_hop_count"] = int(token_entry.hop_count)
                        else:
                            safe_req["_remote_readonly"] = False
                            safe_req["_token_worker_depth"] = 0
                            safe_req["_token_hop_count"] = 0
                        self._send(
                            {
                                "type": "runtime_propose",
                                "data": outer.runtime_propose_handler(safe_req),
                                "daemon_pid": os.getpid(),
                            }
                        )
                        return
                    if request_type != "ask":
                        raise DaemonIpcProtocolError(
                            f"Unsupported daemon IPC request type: {request_type!r}"
                        )
                    if outer.ask_handler is None:
                        raise DaemonIpcProtocolError("Daemon IPC ask is not available")

                    syke_db_path = request.get("syke_db_path")
                    question = request.get("question")
                    stream = bool(request.get("stream"))

                    if not isinstance(syke_db_path, str) or not syke_db_path:
                        raise DaemonIpcProtocolError("Missing syke_db_path in daemon IPC request")
                    if not isinstance(question, str) or not question:
                        raise DaemonIpcProtocolError("Missing question in daemon IPC request")

                    def emit(event: AskEvent) -> None:
                        self._send(
                            {
                                "type": "event",
                                "event": {
                                    "type": event.type,
                                    "content": event.content,
                                    "metadata": event.metadata,
                                },
                            }
                        )

                    raw_thinking = request.get("thinking_level")
                    thinking_level_req = (
                        raw_thinking.strip().lower()
                        if isinstance(raw_thinking, str) and raw_thinking.strip()
                        else None
                    )
                    import inspect as _inspect

                    handler_sig = _inspect.signature(outer.ask_handler)
                    if thinking_level_req is not None and (
                        "thinking_level" in handler_sig.parameters
                        or any(
                            p.kind == _inspect.Parameter.VAR_KEYWORD
                            for p in handler_sig.parameters.values()
                        )
                    ):
                        answer, metadata = outer.ask_handler(
                            syke_db_path,
                            question,
                            emit if stream else None,
                            thinking_level=thinking_level_req,
                        )
                    else:
                        answer, metadata = outer.ask_handler(
                            syke_db_path,
                            question,
                            emit if stream else None,
                        )
                    self._send(
                        {
                            "type": "result",
                            "answer": answer,
                            "metadata": metadata,
                            "daemon_pid": os.getpid(),
                        }
                    )
                except _DaemonIpcClientDisconnected:
                    logger.debug("Daemon IPC client disconnected before request completion")
                    return
                except Exception as exc:
                    logger.warning("Daemon IPC request failed", exc_info=True)
                    try:
                        self._send(
                            {
                                "type": "error",
                                "error": str(exc),
                                "error_type": type(exc).__name__,
                                "daemon_pid": os.getpid(),
                            }
                        )
                    except _DaemonIpcClientDisconnected:
                        logger.debug("Daemon IPC client disconnected while sending error response")
                        return

        try:
            if self.socket_path.parent.is_symlink():
                raise OSError(f"Refusing symlinked daemon IPC directory: {self.socket_path.parent}")
            self.socket_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            uid = getattr(os, "getuid", None)
            if callable(uid):
                st = self.socket_path.parent.lstat()
                if st.st_uid != uid():
                    raise OSError(
                        f"Refusing IPC dir not owned by current user: {self.socket_path.parent}"
                    )
                os.chmod(self.socket_path.parent, 0o700)
            if self.socket_path.is_symlink():
                raise OSError(f"Refusing symlinked daemon IPC socket: {self.socket_path}")
            if self.socket_path.exists():
                reachable, _probe_error = _socket_is_reachable(self.socket_path, timeout=0.25)
                if reachable:
                    logger.info(
                        "Daemon IPC socket already owned by a live daemon at %s",
                        self.socket_path,
                    )
                    return False
                _unlink_socket(self.socket_path)
            try:
                self._server = _ThreadingUnixStreamServer(str(self.socket_path), Handler)
            except OSError:
                logger.info(
                    "Daemon IPC disabled: could not bind socket %s",
                    self.socket_path,
                    exc_info=True,
                )
                self._server = None
                return False
        except OSError:
            logger.info(
                "Daemon IPC disabled: could not prepare socket path %s",
                self.socket_path,
                exc_info=True,
            )
            return False
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self._thread.start()
        try:
            self.socket_path.chmod(0o600)
        except OSError:
            logger.debug(
                "Failed to chmod daemon IPC socket %s",
                self.socket_path,
                exc_info=True,
            )
        return True

    def stop(self) -> None:
        bound = self._server is not None
        if self._server is not None:
            self._server.shutdown()  # stop accepting new connections
            self._handlers_done.wait(timeout=5)  # drain in-flight handlers
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None
        if bound:
            _unlink_socket(self.socket_path)


def ask_via_daemon(
    *,
    user_id: str,
    syke_db_path: str,
    question: str,
    on_event: Callable[[AskEvent], None] | None = None,
    thinking_level: str | None = None,
) -> tuple[str, dict[str, object]]:
    """Send an ask request to the local daemon over Unix domain sockets."""
    if not unix_ipc_supported():
        raise DaemonIpcUnavailable("Unix domain sockets are unavailable on this platform")

    socket_path = socket_path_for_user(user_id)
    if not socket_path.exists():
        raise DaemonIpcUnavailable(f"Daemon IPC socket not found at {socket_path}")

    request: dict[str, Any] = {
        "protocol": IPC_PROTOCOL_VERSION,
        "type": "ask",
        "user_id": user_id,
        "syke_db_path": syke_db_path,
        "question": question,
        "stream": on_event is not None,
    }
    if isinstance(thinking_level, str) and thinking_level.strip():
        request["thinking_level"] = thinking_level.strip().lower()

    started = time.monotonic()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            if ASK_TIMEOUT > 0:
                sock.settimeout(float(ASK_TIMEOUT) + 5.0)
            sock.connect(str(socket_path))
            sock.sendall(_encode_message(request))

            with sock.makefile("r", encoding="utf-8") as reader:
                for line in reader:
                    message = _decode_message(line)
                    message_type = message.get("type")

                    if message_type == "event":
                        raw_event = message.get("event")
                        if callable(on_event) and isinstance(raw_event, dict):
                            event_type_raw = raw_event.get("type")
                            content = raw_event.get("content")
                            if event_type_raw in {"thinking", "text", "tool_call"} and isinstance(
                                content, str
                            ):
                                event_type = cast(AskEventType, event_type_raw)
                                metadata = raw_event.get("metadata")
                                on_event(
                                    AskEvent(
                                        type=event_type,
                                        content=content,
                                        metadata=metadata if isinstance(metadata, dict) else None,
                                    )
                                )
                        continue

                    if message_type == "result":
                        answer = message.get("answer")
                        metadata = message.get("metadata")
                        if not isinstance(answer, str) or not isinstance(metadata, dict):
                            raise DaemonIpcProtocolError(
                                "Daemon IPC result missing answer or metadata"
                            )
                        response = dict(metadata)
                        response.setdefault("transport", "daemon_ipc")
                        response.setdefault("daemon_pid", message.get("daemon_pid"))
                        response["ipc_roundtrip_ms"] = int((time.monotonic() - started) * 1000)
                        response["ipc_socket_path"] = str(socket_path)
                        return answer, response

                    if message_type == "error":
                        error = message.get("error")
                        detail = error if isinstance(error, str) and error else "daemon IPC error"
                        raw_error_type = message.get("error_type")
                        raise DaemonIpcRemoteError(
                            detail,
                            error_type=raw_error_type if isinstance(raw_error_type, str) else None,
                        )

                    raise DaemonIpcProtocolError(
                        f"Unexpected daemon IPC message type: {message_type!r}"
                    )
    except (OSError, TimeoutError) as exc:
        raise DaemonIpcUnavailable(str(exc)) from exc

    raise DaemonIpcProtocolError("Daemon IPC connection closed without a result")
