"""
Pi agent runtime management.

Provides singleton lifecycle for the persistent Pi process,
managed by the Syke daemon.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from syke.llm.pi_client import PiRuntime

logger = logging.getLogger(__name__)

_runtime: PiRuntime | None = None
_runtime_key: tuple[str, str, str] | None = None
_runtime_lock = threading.RLock()


def _normalize_runtime_key(
    workspace_dir: str | Path,
    session_dir: str | Path,
    model: str | None,
    *,
    thinking_level: str | None = None,
) -> tuple[str, str, str]:
    from syke.llm.pi_client import resolve_pi_launch_binding
    from syke.llm.pi_install import get_installed_pi_version
    from syke.runtime.pi_settings import skills_fingerprint
    from syke.runtime.sandbox import sandbox_runtime_identity

    del thinking_level  # Thinking level switches live via Pi RPC — never restart the process!
    workspace_path = Path(workspace_dir).expanduser().resolve()
    session_path = Path(session_dir).expanduser().resolve()
    binding = resolve_pi_launch_binding(model)
    provider = binding.provider or ""
    skills_fp = skills_fingerprint(workspace_path)
    pi_version = get_installed_pi_version() or ""
    return (
        str(workspace_path),
        str(session_path),
        f"{provider}:{binding.model}:{sandbox_runtime_identity()}:{skills_fp}:{pi_version}",
    )


def get_pi_runtime() -> PiRuntime:
    """Get the active Pi runtime instance. Raises if not started."""
    with _runtime_lock:
        if _runtime is None:
            raise RuntimeError(
                "Pi runtime not initialized. "
                "Start the daemon with runtime='pi' or call start_pi_runtime()."
            )
        return _runtime


def start_pi_runtime(
    workspace_dir: str | Path,
    session_dir: str | Path,
    model: str | None = None,
    *,
    thinking_level: str | None = None,
    user_id: str | None = None,
) -> PiRuntime:
    """Initialize and start the singleton Pi runtime."""
    global _runtime, _runtime_key
    from syke.llm.pi_client import PiRuntime as _PiRuntime

    with _runtime_lock:
        requested_key = _normalize_runtime_key(
            workspace_dir,
            session_dir,
            model,
            thinking_level=thinking_level,
        )

        if _runtime is not None:
            if _runtime.is_alive and _runtime_key == requested_key:
                logger.debug("Pi runtime already running, returning existing instance")
                return _runtime

            if _runtime.is_alive:
                logger.info(
                    "Pi runtime binding change requested (%s -> %s), restarting runtime",
                    _runtime_key,
                    requested_key,
                )
            else:
                logger.info("Cleaning up dead Pi runtime before restarting")
            try:
                _runtime.stop()
            except Exception:
                logger.warning(
                    "Pi runtime stop raised during restart; replacing anyway", exc_info=True
                )
            _runtime = None
            _runtime_key = None

        _runtime = _PiRuntime(
            workspace_dir=workspace_dir,
            session_dir=session_dir,
            model=model,
            thinking_level=thinking_level,
            user_id=user_id,
        )
        _runtime.start(thinking_level=thinking_level)
        _runtime_key = _normalize_runtime_key(
            workspace_dir,
            session_dir,
            model,
            thinking_level=thinking_level,
        )
        return _runtime


def stop_pi_runtime() -> None:
    """Stop the singleton Pi runtime."""
    global _runtime, _runtime_key
    with _runtime_lock:
        if _runtime is not None:
            try:
                _runtime.stop()
            except Exception:
                logger.warning("Pi runtime stop raised; clearing runtime anyway", exc_info=True)
            _runtime = None
            _runtime_key = None
            logger.info("Pi runtime stopped and cleared")
