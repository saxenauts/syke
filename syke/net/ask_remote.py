"""Zero-SSH E2EE remote peer ask & live liveness ping client."""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from uuid_extensions import uuid7

from syke.cli_support.exit_codes import EXIT_RUNTIME
from syke.config_file import THINKING_LEVELS
from syke.daemon.ipc import (
    IPC_DIR,
    DaemonIpcProtocolError,
    DaemonIpcUnavailable,
    daemon_ipc_status,
    daemon_peer_ask,
    daemon_peer_ping,
    poke_daemon_net,
)
from syke.net.devices import active_peer_pubkeys, load_devices_state, load_or_create_device_identity
from syke.net.outbox import NetOutboxDB
from syke.net.peer_state import PeerStateDB
from syke.net.protocol import (
    MAX_ASK_HOPS,
    build_a2a_task_request,
    extract_task_context,
    extract_task_conversation,
)
from syke.net.relay_ws import run_async
from syke.net.sync import drain_outbox_only, queue_envelope_to_peers, sync_once

EXIT_DAEMON_UNAVAILABLE = EXIT_RUNTIME
DEFAULT_ACK_TIMEOUT_S = 8.0
DEFAULT_LIVE_WAIT_S = 120.0
DEFAULT_PING_TIMEOUT_S = 3.0


@dataclass(frozen=True)
class PeerTarget:
    pubkey: str
    name: str
    os_name: str
    can_ask: bool
    last_seen_at: int


class RemotePeerError(RuntimeError):
    """Structured error carrying semantic code + self-healing agent hints."""

    def __init__(
        self,
        *,
        code: str,
        message: str,
        exit_code: int,
        allowed_values: list[str] | None = None,
        do_not_do: str | None = None,
        recovery_hint: str | None = None,
        corrected_command: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code
        self.allowed_values = allowed_values
        self.do_not_do = do_not_do
        self.recovery_hint = recovery_hint
        self.corrected_command = corrected_command


_CLIENT_ONLY_NAME_RE = re.compile(r"^(?:browser|iphone|ipad|android|phone)(?:\s+\d+)?$")


def _list_peer_targets(*, home: Path | None = None) -> list[PeerTarget]:
    state = load_devices_state(home=home)
    active = active_peer_pubkeys(state)
    peers = state.get("peers") or {}
    cards = {c["peer_pubkey"]: c for c in PeerStateDB(home=home).list_peer_cards()}
    out: list[PeerTarget] = []
    for pk in active:
        info = peers.get(pk) or {}
        card = cards.get(pk) or {}
        name = str(info.get("name") or card.get("peer_name") or pk[:12])
        os_name = str(info.get("os") or card.get("os_name") or "unknown")
        caps = card.get("capabilities") if isinstance(card.get("capabilities"), dict) else {}
        is_browser = any(
            m in os_name.lower()
            for m in ("browser", "ipad", "iphone", "macintel", "ios", "android")
        ) or bool(_CLIENT_ONLY_NAME_RE.match(name.strip().lower()))
        can_ask = bool(caps.get("remote_ask", not is_browser))
        out.append(
            PeerTarget(
                pubkey=pk,
                name=name,
                os_name=os_name,
                can_ask=can_ask,
                last_seen_at=int(card.get("last_seen_at") or 0),
            )
        )
    return out


def resolve_peer_target(
    needle: str,
    *,
    question: str = "",
    home: Path | None = None,
    require_ask_capability: bool = True,
) -> PeerTarget:
    """Resolve a peer by exact name, substring/prefix, or pubkey prefix with self-healing errors."""
    targets = _list_peer_targets(home=home)
    askable_names = [t.name for t in targets if t.can_ask]
    all_names = [t.name for t in targets]
    q_preview = question.replace('"', '\\"')[:80] if question else "<question>"

    if not targets:
        raise RemotePeerError(
            code="PEER_NOT_FOUND",
            message="No paired peer machines configured on this device.",
            exit_code=2,
            allowed_values=["local"],
            do_not_do="Do NOT fall back to SSH. Pair machines with `syke peers pair`.",
            recovery_hint=(
                "Run `syke ask` without `--on` for local memory, or pair another machine."
            ),
            corrected_command=f'syke ask "{q_preview}" --json',
        )

    q = needle.strip().lower()
    matched: list[PeerTarget] = []
    if q:
        matched = [
            t
            for t in targets
            if t.name.strip().lower() == q or t.pubkey == q or t.pubkey.startswith(q)
        ]
        if len(matched) > 1:
            exact_pk = [t for t in matched if t.pubkey == q]
            if len(exact_pk) == 1:
                matched = exact_pk
        if not matched:
            # Friendly substring match (e.g. `--on peer-b` matches `office-peer-b`)
            matched = [t for t in targets if q in t.name.lower()]

    if not matched:
        best = askable_names[0] if askable_names else "local"
        corrected = (
            f'syke ask --on {best} "{q_preview}" --json'
            if best != "local"
            else f'syke ask "{q_preview}" --json'
        )
        raise RemotePeerError(
            code="PEER_NOT_FOUND",
            message=f"No paired peer matching {needle!r}. Known peers: {', '.join(all_names)}.",
            exit_code=2,
            allowed_values=["local", *askable_names],
            do_not_do="Do NOT fall back to SSH. Choose a paired peer from `allowed_values`.",
            recovery_hint=f"Use one of: {', '.join(askable_names or ['local'])}",
            corrected_command=corrected,
        )

    if len(matched) > 1:
        matched_sorted = sorted(matched, key=lambda t: (t.name.lower(), t.pubkey))
        candidates = [f"{t.name} ({t.pubkey[:12]})" for t in matched_sorted]
        prefixes = [t.pubkey[:12] for t in matched_sorted]
        best_target = next((t for t in matched_sorted if t.can_ask), matched_sorted[0])
        corrected = (
            f'syke ask --on {best_target.pubkey[:12]} "{q_preview}" --json'
            if best_target.can_ask
            else None
        )
        raise RemotePeerError(
            code="PEER_AMBIGUOUS",
            message=(
                f"Ambiguous peer {needle!r} matches {len(matched)} paired devices: "
                f"{', '.join(candidates)}. Specify an unambiguous pubkey prefix."
            ),
            exit_code=2,
            allowed_values=prefixes,
            do_not_do=(
                "Do NOT fall back to SSH. Specify an unambiguous pubkey prefix from "
                "`allowed_values`."
            ),
            recovery_hint=(
                f"Retry with an unambiguous pubkey prefix, e.g. {best_target.pubkey[:12]}."
            ),
            corrected_command=corrected,
        )

    target = matched[0]
    if require_ask_capability and not target.can_ask:
        best = askable_names[0] if askable_names else "local"
        corrected = (
            f'syke ask --on {best} "{q_preview}" --json'
            if best != "local"
            else f'syke ask "{q_preview}" --json'
        )
        raise RemotePeerError(
            code="PEER_CAPABILITY_MISSING",
            message=f"Peer {target.name!r} ({target.os_name}) does not support remote asks.",
            exit_code=2,
            allowed_values=["local", *askable_names],
            do_not_do="Do NOT fall back to SSH. Route to a peer that supports `ask`.",
            recovery_hint=f"Retry against {best!r} or omit `--on` for local memory.",
            corrected_command=corrected,
        )
    return target


def _network_dir_denied(*, home: Path | None = None) -> bool:
    """Return True when running inside a sandbox where ~/.syke/network is denied."""
    if os.environ.get("SYKE_TOOL_SANDBOX_PROFILE") or os.environ.get("SYKE_DAEMON_RO_SOCKET"):
        return True
    try:
        net_dir = (home or Path.home()).expanduser() / ".syke" / "network"
        if net_dir.exists():
            os.listdir(net_dir)
    except PermissionError:
        return True
    except OSError:
        return False
    return False


def _daemon_ipc_remote_error_cls() -> type[BaseException] | None:
    """Lazily look up DaemonIpcRemoteError when provided by syke.daemon.ipc."""
    try:
        import syke.daemon.ipc as daemon_ipc_mod
    except ImportError:
        return None
    cand = getattr(daemon_ipc_mod, "DaemonIpcRemoteError", None)
    if isinstance(cand, type) and issubclass(cand, BaseException):
        return cand
    return None


def _raise_from_ipc_peer_error(err: dict[str, Any]) -> None:
    raise RemotePeerError(
        code=str(err.get("code") or "REMOTE_PEER_ERROR"),
        message=str(err.get("message") or "Peer request failed"),
        exit_code=int(err.get("exit_code") or 1),
        allowed_values=(
            err.get("allowed_values") if isinstance(err.get("allowed_values"), list) else None
        ),
        do_not_do=str(err["do_not_do"]) if err.get("do_not_do") else None,
        recovery_hint=str(err["recovery_hint"]) if err.get("recovery_hint") else None,
        corrected_command=str(err["corrected_command"]) if err.get("corrected_command") else None,
    )


def ping_peers_live(
    *,
    peer_needle: str | None = None,
    user_id: str,
    timeout_s: float = DEFAULT_PING_TIMEOUT_S,
    home: Path | None = None,
    relay_urls_override: list[str] | None = None,
    allow_ipc_fallback: bool = True,
) -> list[dict[str, Any]]:
    """Send live E2EE `peer/ping` to one or all paired peers and measure `peer/pong` RTT."""
    if (
        allow_ipc_fallback
        and home is None
        and relay_urls_override is None
        and _network_dir_denied()
    ):
        remote_err_cls = _daemon_ipc_remote_error_cls()
        try:
            res = daemon_peer_ping(user_id, peer_needle=peer_needle, timeout_s=timeout_s)
        except Exception as exc:
            if remote_err_cls is not None and isinstance(exc, remote_err_cls):
                raise RemotePeerError(
                    code="DAEMON_REJECTED",
                    message=str(exc) or "Local Syke daemon rejected peer ping request.",
                    exit_code=1,
                ) from exc
            if isinstance(exc, (DaemonIpcUnavailable, DaemonIpcProtocolError, OSError)):
                raise RemotePeerError(
                    code="DAEMON_UNAVAILABLE",
                    message=f"Could not reach local Syke daemon to ping peers: {exc}",
                    exit_code=EXIT_DAEMON_UNAVAILABLE,
                    do_not_do="Do NOT fall back to SSH.",
                    recovery_hint="Ensure `syke setup daemon` is running on this machine.",
                ) from exc
            raise
        if len(res) == 1 and isinstance(res[0], dict) and "_peer_error" in res[0]:
            _raise_from_ipc_peer_error(res[0]["_peer_error"])
        return res

    if peer_needle:
        targets = [resolve_peer_target(peer_needle, home=home, require_ask_capability=False)]
    else:
        targets = _list_peer_targets(home=home)
    if not targets:
        return []

    ping_id = f"ping-{str(uuid7())[:12]}"
    outbox = NetOutboxDB(home=home)
    started_ms = int(time.time() * 1000)

    queue_envelope_to_peers(
        msg_type="peer/ping",
        payload={"ping_id": ping_id, "sent_ms": started_ms},
        target_pubkeys=[t.pubkey for t in targets],
        ttl_s=120,
        priority=10,
        home=home,
    )

    daemon_up = _can_use_host_daemon(user_id, home=home, relay_urls_override=relay_urls_override)
    if daemon_up:
        poke_daemon_net(user_id)
    else:
        run_async(drain_outbox_only(home=home, relay_urls_override=relay_urls_override))

    deadline = time.monotonic() + max(0.5, timeout_s)
    rtts: dict[str, int] = {}
    while time.monotonic() < deadline and len(rtts) < len(targets):
        if not daemon_up:
            try:
                run_async(
                    sync_once(
                        home=home,
                        relay_urls_override=relay_urls_override,
                        user_id=user_id,
                        handle_remote_asks=False,
                    )
                )
            except Exception:
                pass
        for t in targets:
            if t.pubkey in rtts:
                continue
            raw_ts = outbox.get_meta(f"pong:{ping_id}:{t.pubkey}", "")
            if raw_ts.isdigit():
                rtts[t.pubkey] = max(1, int(raw_ts) - started_ms)
        if len(rtts) >= len(targets):
            break
        time.sleep(0.25)

    results: list[dict[str, Any]] = []
    for t in targets:
        rtt = rtts.get(t.pubkey)
        results.append(
            {
                "name": t.name,
                "pubkey_prefix": t.pubkey[:12],
                "os": t.os_name,
                "can_ask": t.can_ask,
                "awake": rtt is not None,
                "rtt_ms": rtt,
            }
        )
    return results


def choose_auto_peer(
    *,
    user_id: str,
    home: Path | None = None,
    relay_urls_override: list[str] | None = None,
    allow_ipc_fallback: bool = True,
) -> PeerTarget:
    """2-second live ping probe selecting the fastest awake ask-capable peer for `--on auto`."""
    askable = [t for t in _list_peer_targets(home=home) if t.can_ask]
    if not askable:
        raise RemotePeerError(
            code="PEER_NOT_FOUND",
            message="No ask-capable peer machines paired yet.",
            exit_code=2,
            allowed_values=["local"],
            do_not_do="Do NOT fall back to SSH. Run `syke ask` locally or pair another machine.",
            recovery_hint="Run `syke ask` without `--on` for local recall.",
        )
    if len(askable) == 1:
        return askable[0]

    pings = ping_peers_live(
        user_id=user_id,
        timeout_s=2.0,
        home=home,
        relay_urls_override=relay_urls_override,
        allow_ipc_fallback=allow_ipc_fallback,
    )
    awake = [p for p in pings if p["awake"] and p["can_ask"]]
    if awake:
        awake.sort(key=lambda p: int(p["rtt_ms"] or 99999))
        best_target = str(awake[0].get("pubkey_prefix") or awake[0]["name"])
        return resolve_peer_target(best_target, home=home, require_ask_capability=True)

    # Fall back to most recently seen peer
    askable.sort(key=lambda t: t.last_seen_at, reverse=True)
    return askable[0]


def _can_use_host_daemon(
    user_id: str,
    *,
    home: Path | None,
    relay_urls_override: list[str] | None,
) -> bool:
    """Only delegate network I/O to the host daemon when targeting the host home & default relay."""
    if home is not None or relay_urls_override is not None:
        return False
    if os.environ.get("SYKE_RELAY_URL", "").strip():
        return False
    try:
        if Path.home().resolve() != IPC_DIR.parent.parent.resolve():
            return False
    except OSError:
        return False
    return bool(daemon_ipc_status(user_id).get("ok"))


def list_remote_peer_jobs(
    *,
    user_id: str,
    limit: int = 25,
    home: Path | None = None,
    allow_ipc_fallback: bool = True,
) -> list[dict[str, Any]]:
    """List outbound remote ask jobs directly or via daemon IPC when sandboxed."""
    if allow_ipc_fallback and home is None and _network_dir_denied():
        remote_err_cls = _daemon_ipc_remote_error_cls()
        try:
            import syke.daemon.ipc as daemon_ipc_mod

            daemon_peer_jobs = getattr(daemon_ipc_mod, "daemon_peer_jobs", None)
        except ImportError as exc:
            raise RemotePeerError(
                code="DAEMON_UNAVAILABLE",
                message=f"Could not reach local Syke daemon to list remote ask jobs: {exc}",
                exit_code=EXIT_DAEMON_UNAVAILABLE,
                do_not_do="Do NOT fall back to SSH.",
                recovery_hint="Ensure `syke setup daemon` is running on this machine.",
            ) from exc
        if not callable(daemon_peer_jobs):
            raise RemotePeerError(
                code="DAEMON_UNAVAILABLE",
                message="Local Syke daemon IPC does not expose peer_jobs.",
                exit_code=EXIT_DAEMON_UNAVAILABLE,
                do_not_do="Do NOT fall back to SSH.",
                recovery_hint=(
                    "Ensure `syke setup daemon` is running and up to date on this machine."
                ),
            )
        try:
            try:
                res = daemon_peer_jobs(user_id, limit=limit)
            except TypeError:
                res = daemon_peer_jobs(user_id)
        except Exception as exc:
            if remote_err_cls is not None and isinstance(exc, remote_err_cls):
                raise RemotePeerError(
                    code="DAEMON_REJECTED",
                    message=str(exc) or "Local Syke daemon rejected peer jobs request.",
                    exit_code=1,
                ) from exc
            if isinstance(exc, (DaemonIpcUnavailable, DaemonIpcProtocolError, OSError)):
                raise RemotePeerError(
                    code="DAEMON_UNAVAILABLE",
                    message=f"Could not reach local Syke daemon to list remote ask jobs: {exc}",
                    exit_code=EXIT_DAEMON_UNAVAILABLE,
                    do_not_do="Do NOT fall back to SSH.",
                    recovery_hint="Ensure `syke setup daemon` is running on this machine.",
                ) from exc
            raise
        if isinstance(res, dict) and isinstance(res.get("_peer_error"), dict):
            _raise_from_ipc_peer_error(res["_peer_error"])
        if isinstance(res, dict) and res.get("ok") is False:
            err = res.get("error")
            if isinstance(err, dict):
                _raise_from_ipc_peer_error(err)
            raise RemotePeerError(
                code="DAEMON_REJECTED",
                message=str(err or "Failed to list remote ask jobs."),
                exit_code=1,
            )
        raw_jobs = res.get("jobs") if isinstance(res, dict) else res
        if not isinstance(raw_jobs, list):
            raise RemotePeerError(
                code="DAEMON_UNAVAILABLE",
                message="Invalid peer_jobs payload from local Syke daemon.",
                exit_code=EXIT_DAEMON_UNAVAILABLE,
            )
        return [j for j in raw_jobs if isinstance(j, dict)][: max(0, int(limit))]

    return NetOutboxDB(home=home).list_remote_jobs(direction="outbound", limit=limit)


def wait_for_remote_job(
    job_id: str,
    *,
    user_id: str,
    wait_s: float = DEFAULT_LIVE_WAIT_S,
    ack_timeout_s: float | None = None,
    on_status: Callable[[str, str], None] | None = None,
    home: Path | None = None,
    relay_urls_override: list[str] | None = None,
    allow_ipc_fallback: bool = True,
) -> dict[str, Any]:
    """Wait for an outbound remote ask job via daemon push or fallback sync polling."""
    if (
        allow_ipc_fallback
        and home is None
        and relay_urls_override is None
        and _network_dir_denied()
    ):
        remote_err_cls = _daemon_ipc_remote_error_cls()
        try:
            import syke.daemon.ipc as daemon_ipc_mod

            daemon_peer_job_get = getattr(daemon_ipc_mod, "daemon_peer_job_get", None)
        except ImportError as exc:
            raise RemotePeerError(
                code="DAEMON_UNAVAILABLE",
                message=f"Could not reach local Syke daemon to inspect remote ask job: {exc}",
                exit_code=EXIT_DAEMON_UNAVAILABLE,
                do_not_do="Do NOT fall back to SSH.",
                recovery_hint="Ensure `syke setup daemon` is running on this machine.",
            ) from exc
        if not callable(daemon_peer_job_get):
            raise RemotePeerError(
                code="DAEMON_UNAVAILABLE",
                message="Local Syke daemon IPC does not expose peer_job_get.",
                exit_code=EXIT_DAEMON_UNAVAILABLE,
                do_not_do="Do NOT fall back to SSH.",
                recovery_hint=(
                    "Ensure `syke setup daemon` is running and up to date on this machine."
                ),
            )
        try:
            try:
                res = daemon_peer_job_get(user_id, job_id=job_id, wait_s=wait_s)
            except TypeError:
                res = daemon_peer_job_get(user_id, job_id=job_id)
        except Exception as exc:
            if remote_err_cls is not None and isinstance(exc, remote_err_cls):
                raise RemotePeerError(
                    code="DAEMON_REJECTED",
                    message=str(exc) or f"Daemon rejected job lookup for {job_id!r}.",
                    exit_code=1,
                ) from exc
            if isinstance(exc, (DaemonIpcUnavailable, DaemonIpcProtocolError, OSError)):
                raise RemotePeerError(
                    code="DAEMON_UNAVAILABLE",
                    message=f"Could not reach local Syke daemon to inspect remote ask job: {exc}",
                    exit_code=EXIT_DAEMON_UNAVAILABLE,
                    do_not_do="Do NOT fall back to SSH.",
                    recovery_hint="Ensure `syke setup daemon` is running on this machine.",
                ) from exc
            raise
        if isinstance(res, dict) and isinstance(res.get("_peer_error"), dict):
            _raise_from_ipc_peer_error(res["_peer_error"])
        if isinstance(res, dict) and res.get("ok") is False:
            err = res.get("error")
            if isinstance(err, dict):
                _raise_from_ipc_peer_error(err)
            raise RemotePeerError(
                code="JOB_NOT_FOUND",
                message=str(err or f"No remote ask job matching {job_id!r}."),
                exit_code=6,
                recovery_hint="List jobs with `syke ask --jobs --json`.",
            )
        if isinstance(res, dict) and isinstance(res.get("job"), dict):
            return res["job"]
        if isinstance(res, dict) and res.get("job_id"):
            return res
        raise RemotePeerError(
            code="JOB_NOT_FOUND",
            message=f"No remote ask job matching {job_id!r}.",
            exit_code=6,
            recovery_hint="List jobs with `syke ask --jobs --json`.",
        )

    outbox = NetOutboxDB(home=home)
    daemon_up = _can_use_host_daemon(user_id, home=home, relay_urls_override=relay_urls_override)
    started = time.monotonic()
    deadline = started + max(0.0, wait_s)
    last_status = ""
    acked = False
    did_sync = False

    while True:
        job = outbox.get_remote_job(job_id)
        if job is None:
            raise RemotePeerError(
                code="JOB_NOT_FOUND",
                message=f"No remote ask job matching {job_id!r}.",
                exit_code=6,
                recovery_hint="List jobs with `syke ask --jobs --json`.",
            )

        status = str(job.get("status") or "queued")
        if status != last_status:
            last_status = status
            if status == "working":
                acked = True
                if on_status is not None:
                    on_status(
                        "peer_thinking",
                        str(job.get("status_message") or f"{job.get('target_name')} is thinking…"),
                    )
        if status in {"completed", "failed", "expired", "canceled"}:
            return job

        if not daemon_up and not did_sync:
            did_sync = True
            try:
                run_async(
                    sync_once(
                        home=home,
                        relay_urls_override=relay_urls_override,
                        user_id=user_id,
                        handle_remote_asks=False,
                    )
                )
            except Exception:
                pass
            continue

        now = time.monotonic()
        if ack_timeout_s is not None and not acked and (now - started) >= ack_timeout_s:
            return job
        if now >= deadline:
            return job

        if not daemon_up:
            try:
                run_async(
                    sync_once(
                        home=home,
                        relay_urls_override=relay_urls_override,
                        user_id=user_id,
                        handle_remote_asks=False,
                    )
                )
            except Exception:
                pass
        time.sleep(0.25)


def send_remote_peer_ask(
    *,
    peer_needle: str,
    question: str,
    user_id: str,
    wait_s: float = DEFAULT_LIVE_WAIT_S,
    ack_timeout_s: float = DEFAULT_ACK_TIMEOUT_S,
    queue_if_asleep: bool = True,
    ttl_s: int = 3600,
    on_status: Callable[[str, str], None] | None = None,
    home: Path | None = None,
    relay_urls_override: list[str] | None = None,
    hop_count_override: int | None = None,
    visited_pubkeys: list[str] | tuple[str, ...] | None = None,
    allow_ipc_fallback: bool = True,
    page_context: dict[str, str] | None = None,
    conversation: list[dict[str, Any]] | None = None,
    thinking_level: str | None = None,
) -> dict[str, Any]:
    """Send a full-quality E2EE `task/request` to a single paired peer (zero SSH)."""
    if hop_count_override is not None:
        current_hop = max(0, int(hop_count_override))
    else:
        current_hop_raw = os.environ.get("SYKE_ASK_HOP", "0").strip()
        current_hop = int(current_hop_raw) if current_hop_raw.isdigit() else 0
    if current_hop >= MAX_ASK_HOPS:
        raise RemotePeerError(
            code="HOP_LIMIT_EXCEEDED",
            message=f"Refused nested peer ask (hop_count={current_hop} >= {MAX_ASK_HOPS}).",
            exit_code=2,
            do_not_do="Do NOT recurse peer asks or fall back to SSH.",
            recovery_hint="Answer directly from this machine's local Syke store.",
        )

    if visited_pubkeys is not None:
        prior_visited = [str(p).strip().lower() for p in visited_pubkeys if str(p).strip()]
    else:
        raw_visited = os.environ.get("SYKE_ASK_VISITED", "").strip()
        prior_visited = [p.strip().lower() for p in raw_visited.split(",") if p.strip()]

    if (
        allow_ipc_fallback
        and home is None
        and relay_urls_override is None
        and _network_dir_denied()
    ):
        remote_err_cls = _daemon_ipc_remote_error_cls()
        try:
            job = daemon_peer_ask(
                user_id,
                peer_needle=peer_needle,
                question=question,
                wait_s=wait_s,
                ack_timeout_s=ack_timeout_s,
                queue_if_asleep=queue_if_asleep,
                ttl_s=ttl_s,
                hop_count=current_hop,
                visited_pubkeys=prior_visited,
            )
        except Exception as exc:
            if remote_err_cls is not None and isinstance(exc, remote_err_cls):
                raise RemotePeerError(
                    code="DAEMON_REJECTED",
                    message=str(exc) or "Local Syke daemon rejected peer ask request.",
                    exit_code=1,
                ) from exc
            if isinstance(exc, (DaemonIpcUnavailable, DaemonIpcProtocolError, OSError)):
                raise RemotePeerError(
                    code="DAEMON_UNAVAILABLE",
                    message=f"Could not reach local Syke daemon for peer ask: {exc}",
                    exit_code=EXIT_DAEMON_UNAVAILABLE,
                    do_not_do="Do NOT fall back to SSH.",
                    recovery_hint="Ensure `syke setup daemon` is running on this machine.",
                ) from exc
            raise
        if "_peer_error" in job and isinstance(job["_peer_error"], dict):
            _raise_from_ipc_peer_error(job["_peer_error"])
        return job

    if peer_needle.strip().lower() == "auto":
        target = choose_auto_peer(
            user_id=user_id,
            home=home,
            relay_urls_override=relay_urls_override,
            allow_ipc_fallback=allow_ipc_fallback,
        )
    else:
        target = resolve_peer_target(
            peer_needle, question=question, home=home, require_ask_capability=True
        )

    if target.pubkey.lower() in set(prior_visited):
        raise RemotePeerError(
            code="HOP_CYCLE_BLOCKED",
            message=f"Refused cyclic peer ask back to {target.name!r} (already in visited chain).",
            exit_code=2,
            do_not_do="Do NOT bounce a peer ask back to a machine that already handled it.",
            recovery_hint="Answer directly from this machine's local Syke store.",
        )

    dev = load_or_create_device_identity(home=home)
    state = load_devices_state(home=home)
    sender_name = str((state.get("this_device") or {}).get("name") or dev.device_name)
    job_id = f"ask_{str(uuid7()).replace('-', '')[:16]}"

    outbox = NetOutboxDB(home=home)
    outbox.create_outbound_job(
        job_id=job_id,
        target_pubkey=target.pubkey,
        target_name=target.name,
        question=question,
        ttl_s=ttl_s,
    )

    clean_page_ctx = extract_task_context({"page_context": page_context}) if page_context else {}
    clean_conversation = (
        extract_task_conversation({"conversation": conversation}) if conversation else []
    )
    clean_thinking: str | None = None
    if isinstance(thinking_level, str) and thinking_level.strip():
        cand = thinking_level.strip().lower()
        if cand in THINKING_LEVELS:
            clean_thinking = cand

    payload = build_a2a_task_request(
        task_id=job_id,
        question=question,
        sender_name=sender_name,
        page_context=clean_page_ctx or None,
    )
    if clean_conversation:
        payload["conversation"] = clean_conversation
    if clean_thinking:
        payload["thinking_level"] = clean_thinking

    chain_visited = list(dict.fromkeys([*prior_visited, dev.pubkey_hex.lower()]))
    queued = queue_envelope_to_peers(
        msg_type="task/request",
        payload=payload,
        target_pubkeys=[target.pubkey],
        ttl_s=ttl_s,
        hop_count=current_hop + 1,
        visited_pubkeys=chain_visited,
        priority=15,
        home=home,
    )
    if not queued:
        raise RemotePeerError(
            code="NOT_PAIRED",
            message="This machine does not have a signed own_device cert yet.",
            exit_code=3,
            recovery_hint="Pair this machine via `syke peers pair` or `syke peers join`.",
        )

    daemon_up = _can_use_host_daemon(user_id, home=home, relay_urls_override=relay_urls_override)
    if daemon_up:
        poke_daemon_net(user_id)
    else:
        run_async(drain_outbox_only(home=home, relay_urls_override=relay_urls_override))

    if on_status is not None:
        on_status("sent", f"Sent encrypted ask to {target.name} (waiting for awake ACK…)")

    if wait_s <= 0.0 and ack_timeout_s <= 0.0 and queue_if_asleep:
        return outbox.get_remote_job(job_id) or {
            "job_id": job_id,
            "target_pubkey": target.pubkey,
            "target_name": target.name,
            "question": question,
            "status": "queued",
        }

    job = wait_for_remote_job(
        job_id,
        user_id=user_id,
        wait_s=wait_s,
        ack_timeout_s=ack_timeout_s,
        on_status=on_status,
        home=home,
        relay_urls_override=relay_urls_override,
        allow_ipc_fallback=allow_ipc_fallback,
    )

    if job.get("status") == "queued" and not queue_if_asleep:
        raise RemotePeerError(
            code="PEER_ASLEEP",
            message=(
                f"Peer {target.name!r} did not respond within {int(ack_timeout_s)}s "
                "(likely asleep)."
            ),
            exit_code=21,
            do_not_do="Do NOT fall back to SSH. Sleeping laptops transmit 0 bytes by design.",
            recovery_hint=(
                f"Check cached notes with `syke peers notes --from {target.name} --json`, "
                f"ask locally with `syke ask`, or drop `--no-queue` to queue for wake."
            ),
            corrected_command=f'syke ask --on {target.name} "{question[:80]}" --json',
        )

    return job
