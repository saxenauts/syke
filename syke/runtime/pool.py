"""Bounded warm Pi runtime pools with exclusive thread-affinity leases.

Separates interactive chat (`foreground_pool`), remote/phone read-only asks
(`remote_ro_pool`), and background workers (`worker_pool`) from the dedicated
Consolidation/Synthesis runtime so 15-minute wakes never block live conversation,
and concurrent turns never call ``switch_session`` on an active Pi process.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from syke.llm.pi_client import PiRuntime, resolve_pi_launch_binding
from syke.llm.pi_install import get_installed_pi_version
from syke.runtime.pi_settings import skills_fingerprint
from syke.runtime.sandbox import sandbox_runtime_identity

logger = logging.getLogger(__name__)

_IDLE_REAP_SECONDS = 600.0


@dataclass
class _PoolSlot:
    runtime: PiRuntime
    binding_key: str
    in_use: bool = False
    affinity_key: str | None = None
    last_used_at: float = field(default_factory=time.monotonic)


class RuntimeLease:
    """Exclusive checkout of one warm PiRuntime slot."""

    def __init__(self, pool: PiRuntimePool, slot: _PoolSlot) -> None:
        self._pool = pool
        self._slot = slot
        self._released = False

    @property
    def runtime(self) -> PiRuntime:
        return self._slot.runtime

    def set_affinity(self, affinity_key: str | None) -> None:
        self._slot.affinity_key = affinity_key

    def release(self, *, discard: bool = False) -> None:
        if self._released:
            return
        self._released = True
        self._pool._release(self._slot, discard=discard)

    def __enter__(self) -> RuntimeLease:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        discard = not self._slot.runtime.is_alive
        self.release(discard=discard)


class PiRuntimePool:
    """Bounded pool of warm PiRuntime processes sharing one sandbox role."""

    def __init__(
        self,
        *,
        name: str,
        max_size: int = 2,
        min_warm: int = 1,
        workspace_ro: bool = True,
        deny_network: bool = False,
        remote_readonly: bool = False,
        allow_ro_socket: bool = True,
        default_thinking_level: str = "high",
    ) -> None:
        self.name = name
        self.max_size = max(1, int(max_size))
        self.min_warm = max(0, min(int(min_warm), self.max_size))
        self.workspace_ro = bool(workspace_ro)
        self.deny_network = bool(deny_network)
        self.remote_readonly = bool(remote_readonly)
        self.allow_ro_socket = bool(allow_ro_socket)
        self.default_thinking_level = default_thinking_level
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._slots: list[_PoolSlot] = []
        self._creating = 0
        self._stopped = False

    def _binding_key(
        self,
        workspace_dir: Path,
        session_dir: Path,
        model: str | None,
        extra_deny_paths: list[str] | tuple[str, ...] | None,
    ) -> str:
        ws = workspace_dir.resolve()
        binding = resolve_pi_launch_binding(model)
        sb = sandbox_runtime_identity(
            remote_readonly=self.remote_readonly,
            workspace_ro=self.workspace_ro,
            deny_network=self.deny_network,
            extra_deny_paths=extra_deny_paths,
            allow_ro_socket=self.allow_ro_socket,
        )
        skills_fp = skills_fingerprint(ws)
        pi_version = get_installed_pi_version() or ""
        return (
            f"{ws}|{session_dir.resolve()}|"
            f"{binding.provider or ''}:{binding.model}|{sb}|{skills_fp}|{pi_version}"
        )

    def acquire(
        self,
        *,
        workspace_dir: str | Path,
        session_dir: str | Path,
        model: str | None = None,
        thinking_level: str | None = None,
        affinity_key: str | None = None,
        daemon_socket_path: Path | None = None,
        extra_deny_paths: list[str] | tuple[str, ...] | None = None,
        extra_env: dict[str, str] | None = None,
        user_id: str | None = None,
        timeout: float = 60.0,
    ) -> RuntimeLease:
        ws = Path(workspace_dir).expanduser().resolve()
        sdir = Path(session_dir).expanduser().resolve()
        bkey = self._binding_key(ws, sdir, model, extra_deny_paths)
        deadline = time.time() + max(timeout, 1.0)
        to_stop: list[PiRuntime] = []

        try:
            while True:
                should_spawn = False
                with self._cond:
                    if self._stopped:
                        raise RuntimeError(f"PiRuntimePool({self.name}) is stopped")

                    # Prune dead slots and proactively evict any idle slot with a stale binding key.
                    alive_slots: list[_PoolSlot] = []
                    for slot in self._slots:
                        if not slot.in_use and (
                            not slot.runtime.is_alive or slot.binding_key != bkey
                        ):
                            to_stop.append(slot.runtime)
                        else:
                            alive_slots.append(slot)
                    self._slots = alive_slots

                    # 1. Prefer an idle slot already holding this thread's affinity & binding.
                    chosen: _PoolSlot | None = None
                    if affinity_key:
                        for slot in self._slots:
                            if (
                                not slot.in_use
                                and slot.binding_key == bkey
                                and slot.affinity_key == affinity_key
                            ):
                                chosen = slot
                                break

                    # 2. Otherwise pick the most recently used idle slot with matching binding.
                    if chosen is None:
                        matching_idle = [
                            s for s in self._slots if not s.in_use and s.binding_key == bkey
                        ]
                        if matching_idle:
                            matching_idle.sort(key=lambda s: s.last_used_at, reverse=True)
                            chosen = matching_idle[0]

                    if chosen is not None:
                        chosen.in_use = True
                        chosen.last_used_at = time.monotonic()
                        if affinity_key:
                            chosen.affinity_key = affinity_key
                        lease = RuntimeLease(self, chosen)
                        break

                    if (len(self._slots) + self._creating) < self.max_size:
                        self._creating += 1
                        should_spawn = True
                        break

                    remaining = deadline - time.time()
                    if remaining <= 0:
                        raise TimeoutError(
                            f"Timed out waiting for an available Pi slot in pool '{self.name}'"
                        )
                    self._cond.wait(timeout=min(remaining, 1.0))
        except Exception:
            for old_rt in to_stop:
                try:
                    old_rt.stop()
                except Exception:
                    pass
            raise

        for old_rt in to_stop:
            try:
                old_rt.stop()
            except Exception:
                pass

        if not should_spawn:
            return lease

        # Spawn outside the pool lock so other slots stay responsive.
        spawned: PiRuntime | None = None
        try:
            eff_thinking = thinking_level or self.default_thinking_level
            spawn_env = dict(extra_env or {})
            if self.remote_readonly or self.workspace_ro:
                spawn_env.setdefault("SYKE_DYNAMIC_IPC_TOKEN", "1")
            spawned = PiRuntime(
                workspace_dir=ws,
                session_dir=sdir,
                model=model,
                thinking_level=eff_thinking,
                remote_readonly=self.remote_readonly,
                workspace_ro=self.workspace_ro,
                deny_network=self.deny_network,
                extra_deny_paths=list(extra_deny_paths) if extra_deny_paths else None,
                allow_ro_socket=self.allow_ro_socket,
                daemon_socket_path=daemon_socket_path,
                extra_env=spawn_env,
                user_id=user_id,
            )
            spawned.start(thinking_level=eff_thinking)
        except Exception:
            if spawned is not None:
                try:
                    spawned.stop()
                except Exception:
                    pass
            with self._cond:
                self._creating = max(0, self._creating - 1)
                self._cond.notify_all()
            raise

        with self._cond:
            self._creating = max(0, self._creating - 1)
            if self._stopped:
                self._cond.notify_all()
                try:
                    spawned.stop()
                except Exception:
                    pass
                raise RuntimeError(f"PiRuntimePool({self.name}) stopped during startup")
            slot = _PoolSlot(
                runtime=spawned,
                binding_key=bkey,
                in_use=True,
                affinity_key=affinity_key,
                last_used_at=time.monotonic(),
            )
            self._slots.append(slot)
            self._cond.notify_all()
            return RuntimeLease(self, slot)

    def _release(self, slot: _PoolSlot, *, discard: bool = False) -> None:
        to_stop: list[PiRuntime] = []
        now = time.monotonic()
        with self._cond:
            if discard or self._stopped or not slot.runtime.is_alive:
                if slot in self._slots:
                    self._slots.remove(slot)
                to_stop.append(slot.runtime)
            else:
                slot.in_use = False
                slot.last_used_at = now
                # Reap excess idle slots above min_warm past idle timeout.
                idle = [s for s in self._slots if not s.in_use]
                if len(idle) > self.min_warm:
                    idle.sort(key=lambda s: s.last_used_at)
                    for candidate in idle[: len(idle) - self.min_warm]:
                        if (now - candidate.last_used_at) >= _IDLE_REAP_SECONDS:
                            self._slots.remove(candidate)
                            to_stop.append(candidate.runtime)
            self._cond.notify_all()

        for rt in to_stop:
            try:
                rt.stop()
            except Exception:
                pass

    def prewarm(
        self,
        *,
        workspace_dir: str | Path,
        session_dir: str | Path,
        model: str | None = None,
        thinking_level: str | None = None,
        daemon_socket_path: Path | None = None,
        extra_deny_paths: list[str] | tuple[str, ...] | None = None,
        user_id: str | None = None,
    ) -> bool:
        """Warm one slot if the pool currently has none alive."""
        with self._lock:
            if self._stopped or any(s.runtime.is_alive for s in self._slots) or self._creating > 0:
                return False
        try:
            with self.acquire(
                workspace_dir=workspace_dir,
                session_dir=session_dir,
                model=model,
                thinking_level=thinking_level,
                daemon_socket_path=daemon_socket_path,
                extra_deny_paths=extra_deny_paths,
                user_id=user_id,
                timeout=15.0,
            ):
                return True
        except Exception as exc:
            logger.debug("Pool '%s' prewarm skipped: %s", self.name, exc)
            return False

    def evict_idle(self) -> int:
        """Stop and remove all currently idle slots without interrupting busy slots."""
        to_stop: list[PiRuntime] = []
        with self._cond:
            busy_slots: list[_PoolSlot] = []
            for slot in self._slots:
                if slot.in_use:
                    busy_slots.append(slot)
                else:
                    to_stop.append(slot.runtime)
            self._slots = busy_slots
            if to_stop:
                self._cond.notify_all()
        for rt in to_stop:
            try:
                rt.stop()
            except Exception:
                pass
        return len(to_stop)

    def stop_all(self) -> None:
        with self._cond:
            self._stopped = True
            slots = list(self._slots)
            self._slots.clear()
            self._cond.notify_all()
        for slot in slots:
            try:
                slot.runtime.stop()
            except Exception:
                pass

    def reset_for_reuse(self) -> None:
        """Allow pool to serve again after stop_all (used in daemon restart / tests)."""
        self.stop_all()
        with self._cond:
            self._stopped = False

    def status(self) -> dict[str, Any]:
        with self._lock:
            alive = sum(1 for s in self._slots if s.runtime.is_alive)
            busy = sum(1 for s in self._slots if s.in_use)
            return {
                "name": self.name,
                "max_size": self.max_size,
                "alive": alive,
                "busy": busy,
                "creating": self._creating,
            }


class SykeRuntimePools:
    """Process-wide registry holding Foreground, Remote RO, and Worker Pi pools."""

    def __init__(self) -> None:
        self.foreground = PiRuntimePool(
            name="foreground",
            max_size=2,
            min_warm=1,
            workspace_ro=True,
            deny_network=False,
            remote_readonly=False,
            allow_ro_socket=True,
            default_thinking_level="high",
        )
        self.remote_ro = PiRuntimePool(
            name="remote_ro",
            max_size=2,
            min_warm=1,
            workspace_ro=True,
            deny_network=True,
            remote_readonly=True,
            allow_ro_socket=True,
            default_thinking_level="high",
        )
        self.worker_ro = PiRuntimePool(
            name="worker_ro",
            max_size=2,
            min_warm=0,
            workspace_ro=True,
            deny_network=False,
            remote_readonly=False,
            allow_ro_socket=True,
            default_thinking_level="high",
        )
        self.worker_untrusted = PiRuntimePool(
            name="worker_untrusted",
            max_size=2,
            min_warm=0,
            workspace_ro=True,
            deny_network=True,
            remote_readonly=True,
            allow_ro_socket=False,
            default_thinking_level="high",
        )

    def evict_idle_all(self) -> int:
        """Evict all idle slots across foreground, remote RO, and worker pools."""
        return sum(
            pool.evict_idle()
            for pool in (self.foreground, self.remote_ro, self.worker_ro, self.worker_untrusted)
        )

    def stop_all(self) -> None:
        for pool in (self.foreground, self.remote_ro, self.worker_ro, self.worker_untrusted):
            pool.stop_all()

    def reset(self) -> None:
        for pool in (self.foreground, self.remote_ro, self.worker_ro, self.worker_untrusted):
            pool.reset_for_reuse()

    def status(self) -> dict[str, Any]:
        return {
            "foreground": self.foreground.status(),
            "remote_ro": self.remote_ro.status(),
            "worker_ro": self.worker_ro.status(),
            "worker_untrusted": self.worker_untrusted.status(),
        }


_pools_lock = threading.Lock()
_pools: SykeRuntimePools | None = None


def get_runtime_pools() -> SykeRuntimePools:
    global _pools
    with _pools_lock:
        if _pools is None:
            _pools = SykeRuntimePools()
        return _pools


def stop_runtime_pools() -> None:
    global _pools
    with _pools_lock:
        pools = _pools
        _pools = None
    if pools is not None:
        pools.stop_all()


@contextmanager
def checkout_pool_runtime(
    pool_name: str,
    **kwargs: Any,
) -> Iterator[RuntimeLease]:
    pools = get_runtime_pools()
    pool = getattr(pools, pool_name)
    lease = pool.acquire(**kwargs)
    try:
        yield lease
    finally:
        lease.release(discard=not lease.runtime.is_alive)
