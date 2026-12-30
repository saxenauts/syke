"""Persistent Pi agent runtime.

Syke treats Pi as the canonical agent runtime. This client manages a long-lived
Pi RPC subprocess, prepares its process environment, and turns Pi's RPC event
stream into structured runtime results.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from syke.config import SYNC_THINKING_LEVEL
from syke.config_file import THINKING_LEVELS
from syke.llm import pi_catalog as _pi_catalog
from syke.llm import pi_install as _pi_install
from syke.llm import pi_rpc as _pi_rpc
from syke.runtime.child_env import temp_paths_from_env
from syke.runtime.pi_settings import (
    configure_pi_workspace,
    launch_skill_paths,
    record_launch_identity,
)

logger = logging.getLogger(__name__)

# A provider can fail one model call (a bad gateway backend, a rejected request)
# while the next identical call succeeds. Pi retries only errors it knows are
# transient, so a single failed call would otherwise end the whole operation.
PROVIDER_ERROR_RETRIES = 2
PROVIDER_ERROR_RETRY_PROMPT = (
    "The last model request failed at the provider before you could respond. "
    "Continue from where you left off."
)
MIN_RETRY_SECONDS = 5.0
RATE_LIMIT_BACKOFF_SECONDS: tuple[float, ...] = (2.0, 6.0)
MAX_RATE_LIMIT_RETRY_WAIT_SECONDS = 65.0

_STATUS_CODE_RE = re.compile(r"(?:^|[\s:(\[=,/-])(?:http\s*)?(401|402|429)\b(?!\.\d)", re.I)
_BILLING_PHRASES = (
    "payment required",
    "credits are depleted",
    "prepayment credits",
    "insufficient_quota",
    "insufficient balance",
    "credit balance",
)
_AUTH_PHRASES = (
    "invalid_api_key",
    "api_key_invalid",
    "unauthorized",
    "authentication_error",
    "token expired",
    "invalid_grant",
)
_RATE_LIMIT_PHRASES = (
    "too many requests",
    "rate_limit",
    "rate limit",
    "resource_exhausted",
    "retry-after",
    "please retry in",
)
_RETRY_SECONDS_RE = re.compile(
    r"(?:retry(?:\s+in|\s+after|[-_ ]after|delay)[\"']?\s*[:=\s]?\s*[\"']?)"
    r"(\d+(?:\.\d+)?)\s*(ms|milliseconds?|s|secs?|seconds?|m|mins?|minutes?)?\b",
    re.I,
)


def classify_provider_error(error: str | None) -> str:
    """Classify provider error as billing, auth, rate_limit, or empty string."""
    raw = str(error or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    codes = {m.group(1) for m in _STATUS_CODE_RE.finditer(raw)}
    if "402" in codes or any(p in low for p in _BILLING_PHRASES):
        return "billing"
    if "401" in codes or any(p in low for p in _AUTH_PHRASES):
        return "auth"
    if "429" in codes or any(p in low for p in _RATE_LIMIT_PHRASES):
        return "rate_limit"
    return ""


def is_fatal_provider_error(error: str | None) -> bool:
    return classify_provider_error(error) in {"billing", "auth"}


def parse_retry_after_seconds(error: str | None) -> float | None:
    """Extract a retry delay hint in seconds (e.g. 'Please retry in 59.5s', 'retry-after: 12')."""
    match = _RETRY_SECONDS_RE.search(str(error or ""))
    if not match:
        return None
    val = float(match.group(1))
    unit = (match.group(2) or "s").lower()
    if unit.startswith("ms") or unit.startswith("millisecond"):
        val /= 1000.0
    elif unit.startswith("m"):
        val *= 60.0
    return val if val > 0.0 else None


# Public API of the Pi runtime package. Callers import installation, catalog,
# and RPC names from pi_client; the implementations live in the sibling
# modules.
PI_BIN = _pi_install.PI_BIN
PI_NODE_BIN = _pi_install.PI_NODE_BIN
PI_PACKAGE = _pi_install.PI_PACKAGE
PI_PACKAGE_VERSION = _pi_install.PI_PACKAGE_VERSION
ensure_node_binary = _pi_install.ensure_node_binary
ensure_pi_binary = _pi_install.ensure_pi_binary
get_pi_version = _pi_install.get_pi_version
resolve_pi_binary = _pi_install.resolve_pi_binary

PiLaunchBinding = _pi_catalog.PiLaunchBinding
PiProviderCatalogEntry = _pi_catalog.PiProviderCatalogEntry
get_pi_provider_catalog = _pi_catalog.get_pi_provider_catalog
probe_pi_provider_connection = _pi_catalog.probe_pi_provider_connection
resolve_pi_launch_binding = _pi_catalog.resolve_pi_launch_binding
run_pi_oauth_login = _pi_catalog.run_pi_oauth_login

PiCycleResult = _pi_rpc.PiCycleResult
RpcEventStream = _pi_rpc.RpcEventStream


def resolve_pi_model(model_override: str | None = None) -> str:
    """Resolve the Pi model through this module's binding seam.

    Kept here rather than aliased to pi_catalog so tests that patch
    ``pi_client.resolve_pi_launch_binding`` also steer model resolution.
    """
    return resolve_pi_launch_binding(model_override).model


_RPC_STOP_STDIN_GRACE_SECONDS = 0.2
_RPC_STOP_TERM_GRACE_SECONDS = 1.0
_PI_BASH_SPILL_NAME = re.compile(r"pi-bash-[0-9a-f]{16}\.log")


def pi_bash_spill_path_from_event(event: dict[str, Any], temp_dir: Path) -> Path | None:
    """Return a bash spill path only when this Pi event owns it."""
    if event.get("toolName") != "bash":
        return None
    event_type = event.get("type")
    if event_type == "tool_execution_update":
        result_key = "partialResult"
    elif event_type == "tool_execution_end":
        result_key = "result"
    else:
        return None
    result = event.get(result_key)
    if not isinstance(result, dict):
        return None
    details = result.get("details")
    raw_path = details.get("fullOutputPath") if isinstance(details, dict) else None
    if not isinstance(raw_path, str) or not raw_path:
        return None

    candidate = Path(raw_path).expanduser().resolve()
    owned_temp_dir = temp_dir.expanduser().resolve()
    if candidate.parent != owned_temp_dir:
        return None
    if _PI_BASH_SPILL_NAME.fullmatch(candidate.name) is None:
        return None
    return candidate


def remove_pi_bash_spills(paths: set[Path]) -> None:
    """Remove spill files reported by one completed Syke operation."""
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Failed to remove Pi bash spill %s: %s", path, exc)


SYKE_SELF_PATH = Path(__file__).parent.parent / "runtime" / "syke_self.md"


def _build_rpc_launch_command(
    *,
    provider: str | None,
    model: str,
    thinking_level: str,
    session_dir: Path,
    skill_paths: list[Path],
    tool_sandbox_profile: Path | None = None,
    sandbox_backend: str | None = None,
    sandbox_deny_paths: list[str] | None = None,
    workspace_dir: Path | None = None,
    runtime_root: Path | None = None,
    remote_readonly: bool = False,
    workspace_ro: bool | None = None,
    deny_network: bool | None = None,
    allow_ro_socket: bool = True,
    use_bundled_host: bool = True,
    extra_env_overrides: dict[str, str] | None = None,
) -> tuple[list[str], dict[str, str]]:
    effective_workspace_ro = bool(remote_readonly) if workspace_ro is None else bool(workspace_ro)
    effective_deny_network = bool(remote_readonly) if deny_network is None else bool(deny_network)

    use_sandbox_extension = (
        tool_sandbox_profile is not None
        or sandbox_backend is not None
        or remote_readonly
        or effective_workspace_ro
        or effective_deny_network
        or not allow_ro_socket
    )

    bundled_host: tuple[Path, Path] | None = None
    if use_bundled_host and resolve_pi_binary is _pi_install.resolve_pi_binary:
        try:
            bundled_host = _pi_install._install_pi_host()
        except Exception as exc:
            logger.debug("Bundled Pi host unavailable, falling back to Pi CLI: %s", exc)
            bundled_host = None

    if bundled_host is not None:
        node_bin, host_script = bundled_host
        cmd = [str(node_bin), str(host_script)]
        if provider:
            cmd.extend(["--provider", provider])
        cmd.extend(
            [
                "--model",
                model,
                "--thinking",
                thinking_level,
                "--session-dir",
                str(session_dir),
                "--system-prompt",
                str(SYKE_SELF_PATH),
                *[arg for path in skill_paths for arg in ("--skill", str(path))],
            ]
        )
        if use_sandbox_extension:
            cmd.append("--syke-sandbox-tools")
    else:
        cmd = [resolve_pi_binary(), "--mode", "rpc"]
        if provider:
            cmd.extend(["--provider", provider])
        cmd.extend(
            [
                "--model",
                model,
                "--thinking",
                thinking_level,
                "--session-dir",
                str(session_dir),
                "--system-prompt",
                str(SYKE_SELF_PATH),
                "--no-context-files",
                "--no-skills",
                *[arg for path in skill_paths for arg in ("--skill", str(path))],
            ]
        )

    extra_env: dict[str, str] = {}
    if effective_workspace_ro:
        extra_env["SYKE_TOOL_READONLY"] = "1"
    if effective_deny_network:
        extra_env["SYKE_SANDBOX_DENY_NET"] = "1"
    elif effective_workspace_ro:
        extra_env["SYKE_SANDBOX_DENY_NET"] = "0"
    if not allow_ro_socket:
        extra_env["SYKE_SANDBOX_NO_IPC"] = "1"
    if os.environ.get("SYKE_ASK_HOP"):
        extra_env["SYKE_ASK_HOP"] = os.environ["SYKE_ASK_HOP"]
    if os.environ.get("SYKE_ASK_VISITED"):
        extra_env["SYKE_ASK_VISITED"] = os.environ["SYKE_ASK_VISITED"]
    if extra_env_overrides:
        for k, v in extra_env_overrides.items():
            if v:
                extra_env[k] = str(v)

    if use_sandbox_extension:
        if bundled_host is None:
            extension = _pi_install._install_pi_tool_extension()
            cmd.extend(
                [
                    "--no-builtin-tools",
                    "--no-extensions",
                    "--extension",
                    str(extension),
                ]
            )
        effective_backend = sandbox_backend or (
            "seatbelt" if tool_sandbox_profile is not None else "restricted_js"
        )
        extra_env["SYKE_SANDBOX_BACKEND"] = effective_backend
        if tool_sandbox_profile is not None:
            extra_env["SYKE_TOOL_SANDBOX_PROFILE"] = str(tool_sandbox_profile)
        if sandbox_deny_paths:
            extra_env["SYKE_SANDBOX_DENY_PATHS"] = json.dumps(sandbox_deny_paths)
        if workspace_dir is not None:
            extra_env["SYKE_SANDBOX_WORKSPACE"] = str(workspace_dir)
        if runtime_root is not None:
            extra_env["SYKE_SANDBOX_RUNTIME"] = str(runtime_root)
    return cmd, extra_env


def _resolve_restricted_socket_path(
    requested: Path | None,
    *,
    active_ro_socket: Path | None,
) -> Path | None:
    """Ensure model tool sandboxes NEVER receive the privileged host daemon socket."""
    from syke.runtime.sandbox import is_restricted_daemon_socket_path

    if requested is not None:
        resolved = requested.expanduser().resolve()
        if is_restricted_daemon_socket_path(resolved):
            return resolved
        if active_ro_socket is not None:
            return active_ro_socket
        if resolved.name.endswith(".sock"):
            return resolved.with_name(resolved.name.removesuffix(".sock") + "-ro.sock")
    return active_ro_socket


class PiRuntime:
    """Persistent Pi agent runtime."""

    def __init__(
        self,
        workspace_dir: str | Path,
        session_dir: str | Path,
        model: str | None = None,
        *,
        thinking_level: str | None = None,
        remote_readonly: bool = False,
        workspace_ro: bool | None = None,
        deny_network: bool | None = None,
        extra_deny_paths: list[str] | tuple[str, ...] | None = None,
        allow_ro_socket: bool = True,
        use_bundled_host: bool = True,
        daemon_socket_path: Path | None = None,
        extra_env: dict[str, str] | None = None,
        user_id: str | None = None,
    ):
        self.workspace_dir = Path(workspace_dir).expanduser().resolve()
        self.session_dir = Path(session_dir).expanduser().resolve()
        if self.session_dir == self.workspace_dir or self.session_dir.is_relative_to(
            self.workspace_dir
        ):
            raise ValueError("Pi session history must be outside the controller workspace")
        self._model_override = model
        self._thinking_level = thinking_level
        self._active_thinking_level: str | None = None
        self._remote_readonly = bool(remote_readonly)
        self._workspace_ro = bool(remote_readonly) if workspace_ro is None else bool(workspace_ro)
        self._deny_network = bool(remote_readonly) if deny_network is None else bool(deny_network)
        self._extra_deny_paths = [
            str(Path(p).expanduser().resolve())
            for p in (extra_deny_paths or ())
            if isinstance(p, str) and p.strip()
        ]
        self._allow_ro_socket = bool(allow_ro_socket)
        self._use_bundled_host = bool(use_bundled_host)
        self._bundled_host_active = False
        self._daemon_socket_path = daemon_socket_path
        self._extra_env = dict(extra_env) if extra_env else {}
        self._user_id = user_id.strip() if isinstance(user_id, str) and user_id.strip() else None
        self._binding_error: str | None = None
        self._resolved_binding: PiLaunchBinding | None = None
        self._binding_resolver = resolve_pi_launch_binding
        try:
            binding = resolve_pi_launch_binding(model)
        except RuntimeError as exc:
            self._binding_error = str(exc)
            provider = _pi_catalog._get_active_provider_spec()
            self.provider = _pi_catalog._pi_provider_name(provider)
            self.model = _pi_catalog._raw_pi_model_request(model)[0]
        else:
            self._resolved_binding = binding
            self.provider = binding.provider
            self.model = binding.model
        self._process: subprocess.Popen[bytes] | None = None
        self._stream: RpcEventStream | None = None
        self._stderr_drain: _pi_rpc._StderrDrain | None = None
        self._sandbox_profile_path: Path | None = None
        self._owned_ipc_token: tuple[Any, str] | None = None
        self._current_session_file: str | None = None
        self._started_at: float | None = None
        self._last_start_duration_ms: int | None = None
        self._start_count = 0
        self._request_id = 0
        self._request_lock = threading.Lock()
        self._stdin_lock = threading.Lock()
        self._prompt_lock = threading.Lock()

    @property
    def is_alive(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def start(self, *, thinking_level: str | None = None) -> None:
        """Start the Pi process in RPC mode."""
        if self.is_alive:
            logger.info("Pi runtime already alive")
            return
        started = time.monotonic()

        # Clean up any leftover resources from a previously crashed process before re-allocating.
        self._revoke_owned_ipc_token()
        self._cleanup_sandbox_profile()

        if (
            self._resolved_binding is not None
            and self._binding_error is None
            and self._start_count == 0
            and resolve_pi_launch_binding is self._binding_resolver
        ):
            binding = self._resolved_binding
        else:
            binding = resolve_pi_launch_binding(self._model_override)
            self._resolved_binding = binding
            self._binding_resolver = resolve_pi_launch_binding
            self._binding_error = None
        self.provider = binding.provider
        self.model = binding.model

        effective_thinking = thinking_level or self._thinking_level or SYNC_THINKING_LEVEL
        if effective_thinking not in THINKING_LEVELS:
            effective_thinking = SYNC_THINKING_LEVEL

        _pi_catalog._prepare_host_oauth_for_runtime(self.provider)
        runtime_env = configure_pi_workspace(
            self.workspace_dir,
            session_dir=self.session_dir,
        )
        skill_paths = launch_skill_paths(self.workspace_dir)
        control_root = self.session_dir.parent
        try:
            record_launch_identity(control_root, [SYKE_SELF_PATH, *skill_paths])
        except (OSError, ValueError) as exc:
            logger.warning("Could not record the launch identity for traces: %s", exc)
        runtime_root = control_root / "runtime"

        from syke.config import DEFAULT_USER
        from syke.daemon.ipc import (
            AMBIENT_SANDBOX_SCOPES,
            REMOTE_READONLY_SCOPES,
            get_active_scoped_registry,
            get_active_scoped_user_id,
        )
        from syke.runtime.sandbox import (
            _credential_deny_paths,
            is_sandbox_disabled,
            sandbox_backend,
            write_sandbox_profile,
        )

        effective_extra_env = dict(self._extra_env)
        resolved_user_id = (
            effective_extra_env.get("SYKE_USER", "").strip()
            or self._user_id
            or get_active_scoped_user_id()
            or os.environ.get("SYKE_USER", "").strip()
            or DEFAULT_USER
        )
        if resolved_user_id:
            effective_extra_env["SYKE_USER"] = resolved_user_id

        active_registry_info = get_active_scoped_registry(resolved_user_id)
        active_registry = active_registry_info[0] if active_registry_info else None
        active_ro_socket = active_registry_info[1] if active_registry_info else None

        if active_registry is None:
            # Out-of-process ask worker inherits its daemon-minted restricted socket & token.
            if not effective_extra_env.get("SYKE_DAEMON_RO_SOCKET"):
                env_ro = os.environ.get("SYKE_DAEMON_RO_SOCKET", "").strip()
                if env_ro:
                    effective_extra_env["SYKE_DAEMON_RO_SOCKET"] = env_ro
            if not effective_extra_env.get("SYKE_IPC_TOKEN"):
                env_tok = os.environ.get("SYKE_IPC_TOKEN", "").strip()
                if env_tok:
                    effective_extra_env["SYKE_IPC_TOKEN"] = env_tok

        effective_ro_socket: Path | None = None
        if self._allow_ro_socket:
            env_ro_sock_raw = effective_extra_env.get("SYKE_DAEMON_RO_SOCKET", "").strip()
            requested_socket = (
                Path(env_ro_sock_raw) if env_ro_sock_raw else self._daemon_socket_path
            )
            effective_ro_socket = _resolve_restricted_socket_path(
                requested_socket,
                active_ro_socket=active_ro_socket,
            )
            if effective_ro_socket is not None:
                effective_extra_env["SYKE_DAEMON_RO_SOCKET"] = str(effective_ro_socket)
        else:
            effective_extra_env.pop("SYKE_DAEMON_RO_SOCKET", None)
            effective_extra_env.pop("SYKE_IPC_TOKEN", None)

        if (
            self._allow_ro_socket
            and active_registry is not None
            and not effective_extra_env.get("SYKE_IPC_TOKEN")
        ):
            if self._remote_readonly:
                hop_raw = (
                    effective_extra_env.get("SYKE_ASK_HOP") or os.environ.get("SYKE_ASK_HOP") or "0"
                ).strip()
                hop_count = int(hop_raw) if hop_raw.isdigit() else 0
                visited_raw = (
                    effective_extra_env.get("SYKE_ASK_VISITED")
                    or os.environ.get("SYKE_ASK_VISITED")
                    or ""
                )
                visited = [p.strip().lower() for p in visited_raw.split(",") if p.strip()]
                token = active_registry.register(
                    scopes=REMOTE_READONLY_SCOPES,
                    hop_count=hop_count,
                    visited_pubkeys=visited,
                )
            else:
                token = active_registry.register(
                    scopes=AMBIENT_SANDBOX_SCOPES,
                    hop_count=0,
                    visited_pubkeys=(),
                )
            self._owned_ipc_token = (active_registry, token)
            effective_extra_env["SYKE_IPC_TOKEN"] = token

        disable_sandbox = (
            is_sandbox_disabled()
            and not self._remote_readonly
            and not self._workspace_ro
            and not self._deny_network
            and self._allow_ro_socket
        )
        active_backend: str | None = None
        sandbox_profile: Path | None = None
        deny_paths: list[str] | None = None

        try:
            if not disable_sandbox:
                active_backend = sandbox_backend()
                deny_paths = list(_credential_deny_paths())
                for extra_deny in self._extra_deny_paths:
                    if extra_deny not in deny_paths:
                        deny_paths.append(extra_deny)
                if active_backend == "seatbelt":
                    preview_env = _pi_catalog._build_pi_process_env(
                        runtime_env, provider=self.provider
                    )
                    sandbox_kwargs: dict[str, Any] = {
                        "control_root": control_root,
                        "runtime_root": runtime_root,
                        "extra_temp_dirs": temp_paths_from_env(preview_env),
                    }
                    if self._remote_readonly:
                        sandbox_kwargs["remote_readonly"] = True
                    if self._workspace_ro != self._remote_readonly:
                        sandbox_kwargs["workspace_ro"] = self._workspace_ro
                    if self._deny_network != self._remote_readonly:
                        sandbox_kwargs["deny_network"] = self._deny_network
                    if self._extra_deny_paths:
                        sandbox_kwargs["extra_deny_paths"] = self._extra_deny_paths
                    if not self._allow_ro_socket:
                        sandbox_kwargs["allow_ro_socket"] = False
                    if effective_ro_socket is not None:
                        sandbox_kwargs["daemon_socket_path"] = effective_ro_socket
                    sandbox_profile = write_sandbox_profile(self.workspace_dir, **sandbox_kwargs)
                    if sandbox_profile:
                        self._sandbox_profile_path = sandbox_profile
                    else:
                        # Fail closed if Seatbelt profile could not be generated.
                        active_backend = "restricted_js"

            launch_kwargs: dict[str, Any] = {
                "provider": self.provider,
                "model": self.model,
                "thinking_level": effective_thinking,
                "session_dir": self.session_dir,
                "skill_paths": skill_paths,
                "tool_sandbox_profile": sandbox_profile,
                "sandbox_backend": active_backend,
                "sandbox_deny_paths": deny_paths,
                "workspace_dir": self.workspace_dir,
                "runtime_root": runtime_root,
                "remote_readonly": self._remote_readonly,
                "extra_env_overrides": effective_extra_env,
            }
            if self._workspace_ro != self._remote_readonly:
                launch_kwargs["workspace_ro"] = self._workspace_ro
            if self._deny_network != self._remote_readonly:
                launch_kwargs["deny_network"] = self._deny_network
            if not self._allow_ro_socket:
                launch_kwargs["allow_ro_socket"] = False
            if not self._use_bundled_host:
                launch_kwargs["use_bundled_host"] = False
            cmd, extra_env = _build_rpc_launch_command(**launch_kwargs)
            self._bundled_host_active = any(Path(part).name == "pi_host.mjs" for part in cmd[:2])
        except Exception:
            self._cleanup_sandbox_profile()
            self._revoke_owned_ipc_token()
            raise

        logger.info(
            "Starting runtime: %s/%s (thinking=%s, sandbox=%s, bundled=%s)",
            self.provider or "auto",
            self.model,
            effective_thinking,
            active_backend or "disabled",
            self._bundled_host_active,
        )

        env = _pi_catalog._build_pi_process_env(
            {**runtime_env, **extra_env}, provider=self.provider
        )

        if active_backend:
            logger.info("Pi host is unsandboxed; model tools use %s sandbox", active_backend)

        logger.debug("Pi runtime command: %s", " ".join(cmd))

        try:
            self._process = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(self.workspace_dir),
                env=env,
                bufsize=0,
                text=False,
            )

            if self._process.stdout is None or self._process.stderr is None:
                raise RuntimeError("Pi failed to expose stdio pipes")

            def _cancel_ui_request(ui_event: dict[str, Any]) -> None:
                req_id = ui_event.get("id")
                if not req_id:
                    return
                try:
                    self._send(
                        {
                            "type": "extension_ui_response",
                            "id": req_id,
                            "cancelled": True,
                        }
                    )
                except RuntimeError:
                    pass

            self._stream = RpcEventStream(
                self._process.stdout,
                on_ui_request=_cancel_ui_request,
            )
            self._stderr_drain = _pi_rpc._StderrDrain(self._process.stderr)
            self._stream.start()
            self._stderr_drain.start()
            self._started_at = time.time()

            self._wait_for_startup_ready(timeout=2.0)
        except Exception:
            try:
                self._stop_locked()
            finally:
                self._bundled_host_active = False
                self._cleanup_sandbox_profile()
                self._revoke_owned_ipc_token()
            raise

        self._last_start_duration_ms = int((time.monotonic() - started) * 1000)
        self._start_count += 1
        self._active_thinking_level = effective_thinking
        logger.debug(
            "Pi runtime started (pid=%s, %dms)",
            self._process.pid,
            self._last_start_duration_ms,
        )

    def _wait_for_startup_ready(self, *, timeout: float = 2.0) -> None:
        """Event-driven readiness check (zero polling sleep)."""
        if self._stream is None:
            return
        probe_id: str | None = None
        if self._process is not None and self._process.stdin is not None:
            with self._request_lock:
                self._request_id += 1
                probe_id = f"req_{self._request_id}"
            self._stream.register_request(probe_id)
            try:
                self._send({"type": "get_state", "id": probe_id})
            except RuntimeError:
                probe_id = None

        if probe_id is not None:
            try:
                resp = self._stream.wait_request(
                    probe_id,
                    timeout=max(timeout, 0.2),
                    is_alive_fn=lambda: self.is_alive,
                )
            except TimeoutError:
                resp = None
            if isinstance(resp, dict):
                if resp.get("success") is False:
                    err = resp.get("error") or "Pi startup probe failed"
                    raise RuntimeError(f"Pi failed to start: {err}")
                data = resp.get("data")
                if isinstance(data, dict) and isinstance(data.get("sessionFile"), str):
                    self._current_session_file = data["sessionFile"]
                return

        if not self.is_alive:
            stderr = self._stderr_drain.get_output() if self._stderr_drain else ""
            raise RuntimeError(f"Pi failed to start: {stderr[:500]}")

    def abort(self) -> None:
        """Thread-safely clear queued messages and abort an in-flight prompt."""
        try:
            self._send({"type": "clear_queue"})
        except RuntimeError:
            pass
        try:
            self._send({"type": "abort"})
        except RuntimeError:
            pass
        stream = self._stream
        if stream is not None:
            signal_fn = getattr(stream, "signal_abort", None)
            if callable(signal_fn):
                signal_fn()

    def steer(self, message: str, *, timeout: float = 10.0) -> dict[str, Any]:
        """Inject a mid-flight steering message at the next safe tool boundary."""
        return self._send_request({"type": "steer", "message": message}, timeout=timeout)

    def follow_up(self, message: str, *, timeout: float = 10.0) -> dict[str, Any]:
        """Queue a follow-up message to run immediately after the current turn settles."""
        return self._send_request({"type": "follow_up", "message": message}, timeout=timeout)

    def clear_queue(self, *, timeout: float = 5.0) -> dict[str, Any]:
        """Clear pending steering and follow-up messages."""
        return self._send_request({"type": "clear_queue"}, timeout=timeout)

    def switch_session(self, session_path: str | Path, *, timeout: float = 15.0) -> dict[str, Any]:
        """Switch an idle warm Pi runtime to an existing JSONL session file."""
        path_str = str(Path(session_path).expanduser().resolve())
        response = self._send_request(
            {"type": "switch_session", "sessionPath": path_str},
            timeout=timeout,
        )
        if not response.get("cancelled"):
            self._current_session_file = path_str
        return response

    def set_model(
        self,
        provider: str,
        model_id: str,
        *,
        thinking_level: str | None = None,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        """Switch model via RPC and ALWAYS re-apply thinking_level (Pi setModel resets it)."""
        target_thinking = thinking_level or self._active_thinking_level
        response = self._send_request(
            {"type": "set_model", "provider": provider, "modelId": model_id},
            timeout=timeout,
        )
        self.provider = provider
        self.model = model_id
        if target_thinking in THINKING_LEVELS:
            self.set_thinking_level(target_thinking, timeout=timeout)
        return response

    def set_turn_context(
        self,
        context: dict[str, Any],
        *,
        reset: bool = False,
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        """Update per-turn context (Band 0/1 sections, IPC token, space) on pi_host.mjs."""
        if not self._bundled_host_active:
            return {"applied": False}
        return self._send_request(
            {"type": "set_turn_context", "context": context, "reset": bool(reset)},
            timeout=timeout,
        )

    def get_messages(self, *, timeout: float = 10.0) -> list[dict[str, Any]]:
        """Return messages in the active Pi session."""
        resp = self._send_request({"type": "get_messages"}, timeout=timeout)
        messages = resp.get("messages") if isinstance(resp, dict) else None
        return messages if isinstance(messages, list) else []

    def compact(
        self,
        *,
        custom_instructions: str | None = None,
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        """Trigger manual compaction on the active Pi session."""
        cmd: dict[str, Any] = {"type": "compact"}
        if custom_instructions:
            cmd["customInstructions"] = custom_instructions
        return self._send_request(cmd, timeout=timeout)

    @property
    def current_session_file(self) -> str | None:
        return self._current_session_file

    def stop(self) -> None:
        """Stop the Pi process gracefully."""
        with self._prompt_lock:
            self._stop_locked()

    def _stop_locked(self) -> None:
        if self._process is None:
            self._cleanup_sandbox_profile()
            self._revoke_owned_ipc_token()
            return

        process = self._process
        pid = getattr(process, "pid", None)
        logger.info("Stopping Pi runtime (pid=%s)", pid)

        with self._stdin_lock:
            stdin = getattr(process, "stdin", None)
            if stdin is not None:
                try:
                    stdin.close()
                except OSError:
                    pass

        poll_fn = getattr(process, "poll", None)
        wait_fn = getattr(process, "wait", None)
        terminate_fn = getattr(process, "terminate", None)
        kill_fn = getattr(process, "kill", None)

        if callable(poll_fn) and poll_fn() is None and callable(wait_fn):
            try:
                wait_fn(timeout=_RPC_STOP_STDIN_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                pass

        if callable(poll_fn) and poll_fn() is None and callable(terminate_fn):
            try:
                terminate_fn()
                if callable(wait_fn):
                    wait_fn(timeout=_RPC_STOP_TERM_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                logger.warning("Pi did not quit gracefully, killing")
                if callable(kill_fn):
                    kill_fn()
                if callable(wait_fn):
                    wait_fn()
            except OSError:
                pass

        self._process = None
        self._stream = None
        self._stderr_drain = None
        self._active_thinking_level = None
        self._current_session_file = None
        self._bundled_host_active = False
        self._cleanup_sandbox_profile()
        self._revoke_owned_ipc_token()
        logger.debug("Pi runtime stopped (was pid=%s)", pid)

    def _revoke_owned_ipc_token(self) -> None:
        owned = self._owned_ipc_token
        self._owned_ipc_token = None
        if owned is None:
            return
        registry, token = owned
        try:
            registry.revoke(token)
        except Exception as exc:
            logger.warning("Failed to revoke scoped IPC token: %s", exc)

    def _cleanup_sandbox_profile(self) -> None:
        sandbox_profile = self._sandbox_profile_path
        self._sandbox_profile_path = None
        if sandbox_profile is None:
            return
        try:
            sandbox_profile.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Failed to remove Pi sandbox profile %s: %s", sandbox_profile, exc)

    def new_session(
        self,
        *,
        parent_session: str | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        """Start a fresh Pi session while reusing the warm runtime process."""
        command: dict[str, Any] = {"type": "new_session"}
        if parent_session:
            command["parentSession"] = parent_session
        response = self._send_request(command, timeout=timeout)
        return response if isinstance(response, dict) else {}

    def get_session_stats(self, *, timeout: float = 10.0) -> dict[str, Any]:
        """Fetch Pi's current per-session stats."""
        response = self._send_request({"type": "get_session_stats"}, timeout=timeout)
        return response if isinstance(response, dict) else {}

    def get_state(self, *, timeout: float = 10.0) -> dict[str, Any]:
        """Fetch Pi's current native session identity and runtime state."""
        response = self._send_request({"type": "get_state"}, timeout=timeout)
        return response if isinstance(response, dict) else {}

    def set_session_name(self, name: str, *, timeout: float = 10.0) -> None:
        """Write a correlation name into Pi's native session."""
        self._send_request({"type": "set_session_name", "name": name}, timeout=timeout)

    def set_thinking_level(self, level: str, *, timeout: float = 10.0) -> dict[str, Any]:
        """Switch Pi's active thinking level via native RPC (Pi clamps per provider)."""
        if level not in THINKING_LEVELS:
            raise ValueError(f"Unsupported thinking level: {level!r}")
        response = self._send_request(
            {"type": "set_thinking_level", "level": level},
            timeout=timeout,
        )
        effective = response.get("thinkingLevel") if isinstance(response, dict) else None
        self._active_thinking_level = (
            effective if isinstance(effective, str) and effective else level
        )
        return response if isinstance(response, dict) else {}

    @staticmethod
    def _wait_stream(
        stream: Any,
        *,
        timeout: float | None,
        cancel_event: threading.Event | None,
    ) -> bool:
        if cancel_event is None:
            return bool(stream.wait(timeout=timeout))
        if cancel_event.is_set():
            return False
        try:
            return bool(stream.wait(timeout=timeout, cancel_event=cancel_event))
        except TypeError:
            return bool(stream.wait(timeout=timeout))

    def prompt(
        self,
        text: str,
        *,
        timeout: float | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        new_session: bool = False,
        session_file: str | Path | None = None,
        session_name: str | None = None,
        cancel_event: threading.Event | None = None,
        thinking_level: str | None = None,
        restore_thinking: bool = True,
        turn_context: dict[str, Any] | None = None,
    ) -> PiCycleResult:
        """Send a prompt to Pi and wait for completion."""
        with self._prompt_lock:
            if not self.is_alive or self._stream is None:
                raise RuntimeError("Pi runtime is not running")

            if cancel_event is not None and cancel_event.is_set():
                return PiCycleResult(
                    status="canceled",
                    output="",
                    thinking=[],
                    tool_calls=[],
                    events=[],
                    num_turns=0,
                    duration_ms=0,
                    input_tokens=None,
                    output_tokens=None,
                    cache_read_tokens=None,
                    cache_write_tokens=None,
                    cost_usd=None,
                    provider=self.provider,
                    response_model=self.model,
                    response_id=None,
                    stop_reason=None,
                    error="canceled",
                )

            # Clear any residual abort/event state from a prior settled turn before
            # preparing the new turn so a canceled slot never poisons future turns.
            self._stream.set_callback(None)
            self._stream.reset()

            def _is_canceled() -> bool:
                return bool(
                    (cancel_event is not None and cancel_event.is_set())
                    or getattr(self._stream, "aborted", False)
                )

            session_state: dict[str, Any] = {}
            target_session_str = (
                str(Path(session_file).expanduser().resolve()) if session_file else None
            )
            if target_session_str and Path(target_session_str).is_file():
                if self._current_session_file != target_session_str:
                    self._stream.set_callback(None)
                    self._stream.reset()
                    self.switch_session(target_session_str, timeout=min(timeout or 15.0, 15.0))
                session_state = self.get_state(timeout=min(timeout or 10.0, 10.0))
                if isinstance(session_state.get("sessionFile"), str):
                    self._current_session_file = session_state["sessionFile"]
                reported_thinking = session_state.get("thinkingLevel")
                if isinstance(reported_thinking, str) and reported_thinking:
                    self._active_thinking_level = reported_thinking
            elif new_session:
                self._stream.set_callback(None)
                self._stream.reset()
                self.new_session(timeout=min(timeout or 30.0, 30.0))
                if session_name:
                    self.set_session_name(session_name, timeout=min(timeout or 10.0, 10.0))
                session_state = self.get_state(timeout=min(timeout or 10.0, 10.0))
                if isinstance(session_state.get("sessionFile"), str):
                    self._current_session_file = session_state["sessionFile"]
                reported_thinking = session_state.get("thinkingLevel")
                if isinstance(reported_thinking, str) and reported_thinking:
                    self._active_thinking_level = reported_thinking

            if self._bundled_host_active:
                self.set_turn_context(
                    turn_context or {},
                    reset=True,
                    timeout=min(timeout or 5.0, 5.0),
                )

            if _is_canceled():
                return PiCycleResult(
                    status="canceled",
                    output="",
                    thinking=[],
                    tool_calls=[],
                    events=[],
                    num_turns=0,
                    duration_ms=0,
                    input_tokens=None,
                    output_tokens=None,
                    cache_read_tokens=None,
                    cache_write_tokens=None,
                    cost_usd=None,
                    provider=self.provider,
                    response_model=self.model,
                    response_id=None,
                    stop_reason=None,
                    session_id=session_state.get("sessionId"),
                    session_file=session_state.get("sessionFile"),
                    session_name=session_state.get("sessionName"),
                    error="canceled",
                )

            prev_thinking_level: str | None = None
            switched_thinking = False
            if (
                isinstance(thinking_level, str)
                and thinking_level in THINKING_LEVELS
                and thinking_level != self._active_thinking_level
            ):
                prev_thinking_level = self._active_thinking_level
                self._stream.set_callback(None)
                self._stream.reset()
                try:
                    self.set_thinking_level(
                        thinking_level,
                        timeout=min(timeout or 10.0, 10.0),
                    )
                    switched_thinking = True
                except Exception as exc:
                    logger.debug(
                        "Pi set_thinking_level(%s) failed; continuing with current level: %s",
                        thinking_level,
                        exc,
                    )

            try:
                return self._run_prompt_locked(
                    text,
                    timeout=timeout,
                    on_event=on_event,
                    cancel_event=cancel_event,
                    session_state=session_state,
                    is_canceled=_is_canceled,
                )
            finally:
                if (
                    restore_thinking
                    and switched_thinking
                    and prev_thinking_level in THINKING_LEVELS
                    and self.is_alive
                    and self._stream is not None
                ):
                    try:
                        self._stream.set_callback(None)
                        self._stream.reset()
                        self.set_thinking_level(prev_thinking_level, timeout=5.0)
                    except Exception:
                        logger.debug("Failed to restore Pi thinking level", exc_info=True)

    def _run_prompt_locked(
        self,
        text: str,
        *,
        timeout: float | None,
        on_event: Callable[[dict[str, Any]], None] | None,
        cancel_event: threading.Event | None,
        session_state: dict[str, Any],
        is_canceled: Callable[[], bool],
    ) -> PiCycleResult:
        assert self._stream is not None
        self._stream.set_callback(on_event)
        self._stream.reset()

        self._send({"type": "prompt", "message": text})
        start = time.time()
        stall_error: str | None = None
        try:
            completed = self._wait_stream(
                self._stream,
                timeout=timeout,
                cancel_event=cancel_event,
            )
        except TimeoutError as exc:
            completed = False
            stall_error = str(exc) or "Pi upstream stream stalled"
            logger.warning("Pi prompt wait timed out/stalled: %s", stall_error)
        retries = 0
        while (
            completed
            and not self._stream.error
            and retries < PROVIDER_ERROR_RETRIES
            and not is_canceled()
        ):
            failed_call = self._stream.get_assistant_error()
            remaining = None if timeout is None else timeout - (time.time() - start)
            if not failed_call or (remaining is not None and remaining < MIN_RETRY_SECONDS):
                break
            error_category = classify_provider_error(failed_call)
            if error_category in {"billing", "auth"}:
                logger.warning(
                    "Pi model call failed with non-retryable %s error (%s); stopping without retry",
                    error_category,
                    failed_call[:200],
                )
                break
            retry_after = parse_retry_after_seconds(failed_call)
            wait_seconds = 0.0
            if retry_after is not None:
                wait_seconds = min(retry_after, MAX_RATE_LIMIT_RETRY_WAIT_SECONDS)
            elif error_category == "rate_limit":
                wait_seconds = RATE_LIMIT_BACKOFF_SECONDS[
                    min(retries, len(RATE_LIMIT_BACKOFF_SECONDS) - 1)
                ]
            if wait_seconds > 0.0:
                if remaining is not None:
                    # Preserve MIN_RETRY_SECONDS (+ small margin) so the retry itself can run.
                    max_wait = max(0.0, remaining - MIN_RETRY_SECONDS - 0.5)
                    wait_seconds = min(wait_seconds, max_wait)
                if wait_seconds > 0.0:
                    logger.warning(
                        "Pi model call hit rate limit (%s); waiting %.2fs before retry %d/%d",
                        failed_call[:200],
                        wait_seconds,
                        retries + 1,
                        PROVIDER_ERROR_RETRIES,
                    )
                    if cancel_event is not None:
                        if cancel_event.wait(timeout=wait_seconds):
                            break
                    else:
                        time.sleep(wait_seconds)
                if is_canceled():
                    break
                remaining = None if timeout is None else timeout - (time.time() - start)
                if remaining is not None and remaining < MIN_RETRY_SECONDS:
                    break
            retries += 1
            logger.warning(
                "Pi model call failed at the provider (%s); retry %d/%d",
                failed_call[:200],
                retries,
                PROVIDER_ERROR_RETRIES,
            )
            self._stream.rearm()
            self._send({"type": "prompt", "message": PROVIDER_ERROR_RETRY_PROMPT})
            try:
                completed = self._wait_stream(
                    self._stream,
                    timeout=remaining,
                    cancel_event=cancel_event,
                )
            except TimeoutError as exc:
                completed = False
                stall_error = str(exc) or "Pi upstream stream stalled"
                logger.warning("Pi retry wait timed out/stalled: %s", stall_error)
                break
        duration_ms = int((time.time() - start) * 1000)

        events = self._stream.events
        usage = self._stream.get_usage()
        message_metadata = self._stream.get_message_metadata()
        assistant_error = self._stream.get_assistant_error()
        provider = message_metadata.get("provider")
        response_model = message_metadata.get("model")
        response_id = message_metadata.get("response_id")
        stop_reason = message_metadata.get("stop_reason")
        stream_closed = bool(getattr(self._stream, "closed", False))

        if is_canceled():
            settled_after_abort = completed
            if not completed and self.is_alive:
                try:
                    self._send({"type": "clear_queue"})
                except RuntimeError:
                    pass
                try:
                    self._send({"type": "abort"})
                except RuntimeError:
                    pass
                wait_abort = getattr(self._stream, "wait_settled_after_abort", None)
                if callable(wait_abort):
                    settled_after_abort = bool(wait_abort(timeout=0.75))
            result = PiCycleResult(
                status="canceled",
                output=self._stream.get_output(),
                thinking=self._stream.get_thinking_chunks(),
                tool_calls=_pi_rpc._dedupe_tool_invocations(self._stream.get_tool_invocations()),
                events=events,
                num_turns=0,
                duration_ms=duration_ms,
                input_tokens=usage["input_tokens"],
                output_tokens=usage["output_tokens"],
                cache_read_tokens=usage["cache_read_tokens"],
                cache_write_tokens=usage["cache_write_tokens"],
                cost_usd=usage["cost_usd"],
                provider=provider,
                response_model=response_model,
                response_id=response_id,
                stop_reason=stop_reason,
                session_id=session_state.get("sessionId"),
                session_file=session_state.get("sessionFile") or self._current_session_file,
                session_name=session_state.get("sessionName"),
                error="canceled",
            )
            self._stream.set_callback(None)
            # Keep the warm Pi process alive whenever clear_queue + abort settles cleanly,
            # resetting the stream so the slot is immediately clean for the next turn.
            if not settled_after_abort or not self.is_alive or stream_closed:
                self._stop_locked()
            else:
                self._stream.reset()
            return result

        if not completed:
            sleep_hit = bool(getattr(self._stream, "sleep_interrupted", False))
            stalled_hit = bool(getattr(self._stream, "stalled", False)) or stall_error is not None
            failure_status = "error" if (stream_closed and not stalled_hit) else "timeout"
            timeout_error = (
                stall_error
                or getattr(self._stream, "stall_error", None)
                or self._stream.error
                or assistant_error
                or (
                    "Pi process exited before completing"
                    if stream_closed
                    else (
                        f"sleep_interrupted: system slept during {timeout}s wait"
                        if sleep_hit
                        else f"Pi did not complete within {timeout}s"
                    )
                )
            )
            result = PiCycleResult(
                status=failure_status,
                output=self._stream.get_output(),
                thinking=self._stream.get_thinking_chunks(),
                tool_calls=_pi_rpc._dedupe_tool_invocations(self._stream.get_tool_invocations()),
                events=events,
                num_turns=0,
                duration_ms=duration_ms,
                input_tokens=usage["input_tokens"],
                output_tokens=usage["output_tokens"],
                cache_read_tokens=usage["cache_read_tokens"],
                cache_write_tokens=usage["cache_write_tokens"],
                cost_usd=usage["cost_usd"],
                provider=provider,
                response_model=response_model,
                response_id=response_id,
                stop_reason=stop_reason,
                session_id=session_state.get("sessionId"),
                session_file=session_state.get("sessionFile") or self._current_session_file,
                session_name=session_state.get("sessionName"),
                error=timeout_error,
            )
            self._stream.set_callback(None)
            self._stop_locked()
            return result

        session_stats = self.get_session_stats(timeout=min(timeout or 10.0, 10.0))
        tool_calls = _pi_rpc._dedupe_tool_invocations(self._stream.get_tool_invocations())
        assistant_messages = session_stats.get("assistantMessages")
        num_turns = assistant_messages if isinstance(assistant_messages, int) else 0
        result = PiCycleResult(
            status="completed"
            if completed and not self._stream.error and not assistant_error
            else "error",
            output=self._stream.get_output(),
            thinking=self._stream.get_thinking_chunks(),
            tool_calls=tool_calls,
            events=events,
            num_turns=num_turns,
            duration_ms=duration_ms,
            input_tokens=usage["input_tokens"],
            output_tokens=usage["output_tokens"],
            cache_read_tokens=usage["cache_read_tokens"],
            cache_write_tokens=usage["cache_write_tokens"],
            cost_usd=usage["cost_usd"],
            provider=provider,
            response_model=response_model,
            response_id=response_id,
            stop_reason=stop_reason,
            session_id=session_state.get("sessionId"),
            session_file=session_state.get("sessionFile"),
            session_name=session_state.get("sessionName"),
            error=self._stream.error or assistant_error,
        )
        self._stream.set_callback(None)
        return result

    def _send(self, message: dict[str, Any]) -> None:
        with self._stdin_lock:
            process = self._process
            stdin = getattr(process, "stdin", None) if process is not None else None
            if stdin is None:
                raise RuntimeError("Pi process not available")
            try:
                line = json.dumps(message, ensure_ascii=False) + "\n"
                raw = line.encode("utf-8")
                try:
                    stdin.write(raw)
                except TypeError:
                    # Compatibility with StringIO test doubles expecting str.
                    stdin.write(line)
                stdin.flush()
            except (BrokenPipeError, OSError, ValueError) as exc:
                raise RuntimeError(f"Failed to send to Pi: {exc}") from exc

    def _send_request(self, command: dict[str, Any], *, timeout: float = 30.0) -> dict[str, Any]:
        if not self.is_alive or self._stream is None:
            raise RuntimeError("Pi runtime is not running")

        with self._request_lock:
            self._request_id += 1
            request_id = f"req_{self._request_id}"

        register_fn = getattr(self._stream, "register_request", None)
        wait_fn = getattr(self._stream, "wait_request", None)
        if callable(register_fn) and callable(wait_fn):
            register_fn(request_id)
            self._send({**command, "id": request_id})
            event = wait_fn(
                request_id,
                timeout=timeout,
                is_alive_fn=lambda: self.is_alive,
            )
            if event is None:
                raise RuntimeError("Pi runtime exited while waiting for RPC response")
            if event.get("success") is False:
                error = event.get("error") or f"Pi request failed: {command.get('type')}"
                raise RuntimeError(str(error))
            data = event.get("data")
            return data if isinstance(data, dict) else {}

        # Fallback for custom test doubles that don't implement register_request/wait_request.
        self._send({**command, "id": request_id})
        deadline = time.time() + max(timeout, 0.1)
        scanned = 0
        while time.time() < deadline:
            events = self._stream.events
            for event in events[scanned:]:
                if event.get("type") != "response" or event.get("id") != request_id:
                    continue
                if event.get("success") is False:
                    error = event.get("error") or f"Pi request failed: {command.get('type')}"
                    raise RuntimeError(str(error))
                data = event.get("data")
                return data if isinstance(data, dict) else {}
            scanned = len(events)
            if not self.is_alive or getattr(self._stream, "closed", False):
                raise RuntimeError("Pi runtime exited while waiting for RPC response")
            time.sleep(0.01)

        raise TimeoutError(f"Timed out waiting for Pi RPC response to {command.get('type')}")

    @property
    def uptime_seconds(self) -> float | None:
        if self._started_at and self.is_alive:
            return time.time() - self._started_at
        return None

    def status(self) -> dict[str, Any]:
        session_count = 0
        if self.session_dir.exists():
            session_count = len(list(self.session_dir.glob("*.jsonl")))
        return {
            "alive": self.is_alive,
            "provider": self.provider,
            "model": self.model,
            "binding_error": self._binding_error,
            "workspace": str(self.workspace_dir),
            "session_dir": str(self.session_dir),
            "pid": self._process.pid if self._process else None,
            "uptime_s": self.uptime_seconds,
            "last_start_ms": self._last_start_duration_ms,
            "start_count": self._start_count,
            "session_count": session_count,
        }
