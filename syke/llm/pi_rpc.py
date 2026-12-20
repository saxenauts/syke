"""Pi RPC event projection and protocol result types."""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from typing import Any, TypedDict

logger = logging.getLogger("syke.llm.pi_client")

DEFAULT_IDLE_STREAM_TIMEOUT_S = 180.0
_UNSET = object()


class PiUsage(TypedDict):
    input_tokens: int | None
    output_tokens: int | None
    cache_read_tokens: int | None
    cache_write_tokens: int | None
    cost_usd: float | None


def _extract_assistant_message(event: dict[str, Any]) -> dict[str, Any] | None:
    event_type = event.get("type")
    if event_type in {"message_start", "message_end", "turn_end"}:
        message = event.get("message")
        if isinstance(message, dict) and message.get("role") == "assistant":
            return message
        return None

    if event_type == "agent_end":
        messages = event.get("messages")
        if isinstance(messages, list):
            for candidate in reversed(messages):
                if isinstance(candidate, dict) and candidate.get("role") == "assistant":
                    return candidate
        return None

    return None


def _extract_message_update_event(event: dict[str, Any]) -> dict[str, Any] | None:
    if event.get("type") != "message_update":
        return None
    inner = event.get("assistantMessageEvent")
    return inner if isinstance(inner, dict) else None


def _extract_message_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if not isinstance(content, list):
        return ""

    chunks: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if block_type == "text" and isinstance(block.get("text"), str):
            chunks.append(block["text"])
    return "".join(chunks)


def _extract_usage_int(usage: dict[str, Any], key: str) -> int | None:
    value = usage.get(key)
    return value if isinstance(value, int) else None


def _extract_tool_invocation(event: dict[str, Any]) -> dict[str, Any] | None:
    if event.get("type") != "tool_execution_start":
        return None
    return {
        "name": str(event.get("toolName") or "tool"),
        "input": event.get("args"),
        "id": event.get("toolCallId"),
    }


def _extract_tool_invocations_from_message(message: dict[str, Any]) -> list[dict[str, Any]]:
    if message.get("role") != "assistant":
        return []

    content = message.get("content")
    if not isinstance(content, list):
        return []

    invocations: list[dict[str, Any]] = []
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "toolCall":
            continue
        name = block.get("name") or "tool"
        invocations.append(
            {
                "name": str(name),
                "input": block.get("arguments"),
                "id": block.get("id"),
            }
        )
    return invocations


def _dedupe_tool_invocations(invocations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    deduped: list[dict[str, Any]] = []
    seen: set[str] = set()
    for invocation in invocations:
        key = str(invocation.get("id") or json.dumps(invocation, sort_keys=True))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(invocation)
    return deduped


class RpcEventStream:
    """Threaded LF-only JSONL reader for Pi's RPC stream.

    Resolves ID-keyed RPC responses immediately via per-request Events (zero
    polling sleep) while preserving wall-clock sliced timeouts (L74 sleep safety).
    """

    def __init__(
        self,
        stdout,
        *,
        on_ui_request: Callable[[dict[str, Any]], None] | None = None,
        idle_timeout_s: float | None = DEFAULT_IDLE_STREAM_TIMEOUT_S,
    ):
        self._stdout = stdout
        self._events: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._done = threading.Event()
        self._settled = False
        self._closed = False
        self._aborted = False
        self._sleep_interrupted = False
        self._stalled = False
        self._stall_error: str | None = None
        self._idle_timeout_s: float | None = idle_timeout_s
        self._active_tool_ids: set[str] = set()
        self._active_tool_anon = 0
        self._last_event_wall = time.time()
        self._last_event_mono = time.monotonic()
        self._thread = threading.Thread(target=self._read_loop, daemon=True)
        self._error: str | None = None
        self._callback: Callable[[dict[str, Any]], None] | None = None
        self._on_ui_request = on_ui_request
        self._pending_requests: dict[str, tuple[threading.Event, list[dict[str, Any]]]] = {}

    def start(self) -> None:
        self._thread.start()

    def set_callback(self, callback: Callable[[dict[str, Any]], None] | None) -> None:
        with self._lock:
            self._callback = callback

    def register_request(self, request_id: str) -> threading.Event:
        ev = threading.Event()
        with self._lock:
            # Check if response already arrived before register (defensive).
            for event in self._events:
                if event.get("type") == "response" and event.get("id") == request_id:
                    holder = [event]
                    ev.set()
                    self._pending_requests[request_id] = (ev, holder)
                    return ev
            self._pending_requests[request_id] = (ev, [])
            if self._closed:
                ev.set()
        return ev

    def wait_request(
        self,
        request_id: str,
        *,
        timeout: float = 30.0,
        is_alive_fn: Callable[[], bool] | None = None,
    ) -> dict[str, Any] | None:
        """Wait for a response matching ``request_id`` using sleep-aware wall-clock slicing."""
        with self._lock:
            entry = self._pending_requests.get(request_id)
        if entry is None:
            return None
        ev, holder = entry
        deadline = time.time() + max(timeout, 0.1)
        try:
            while True:
                remaining = deadline - time.time()
                signaled = ev.wait(timeout=min(max(remaining, 0.0), 5.0))
                with self._lock:
                    if holder:
                        return holder[0]
                    closed = self._closed
                if closed or (is_alive_fn is not None and not is_alive_fn()):
                    return None
                if signaled and not holder:
                    return None
                if remaining <= 0:
                    raise TimeoutError(f"Timed out waiting for Pi RPC response {request_id}")
        finally:
            with self._lock:
                self._pending_requests.pop(request_id, None)

    def _read_loop(self) -> None:
        try:
            for raw_line in self._stdout:
                if isinstance(raw_line, (bytes, bytearray)):
                    line = raw_line.rstrip(b"\r\n").decode("utf-8", errors="replace").strip()
                else:
                    line = raw_line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    logger.debug("Non-JSON line from Pi: %s", line[:200])
                    continue

                callback: Callable[[dict[str, Any]], None] | None = None
                ui_handler: Callable[[dict[str, Any]], None] | None = None
                with self._lock:
                    self._events.append(event)
                    self._last_event_wall = time.time()
                    self._last_event_mono = time.monotonic()
                    callback = self._callback

                    event_type = event.get("type", "")
                    if event_type == "tool_execution_start":
                        tool_call_id = event.get("toolCallId")
                        if isinstance(tool_call_id, str) and tool_call_id:
                            self._active_tool_ids.add(tool_call_id)
                        else:
                            self._active_tool_anon += 1
                    elif event_type == "tool_execution_end":
                        tool_call_id = event.get("toolCallId")
                        if isinstance(tool_call_id, str) and tool_call_id in self._active_tool_ids:
                            self._active_tool_ids.discard(tool_call_id)
                        elif self._active_tool_anon > 0:
                            self._active_tool_anon -= 1
                        elif self._active_tool_ids:
                            self._active_tool_ids.pop()
                    elif event_type == "response":
                        req_id = event.get("id")
                        if isinstance(req_id, str) and req_id in self._pending_requests:
                            ev, holder = self._pending_requests[req_id]
                            holder.append(event)
                            ev.set()
                        elif event.get("success") is False:
                            self._error = event.get("error", "Pi command failed")
                    elif event_type == "agent_settled":
                        self._active_tool_ids.clear()
                        self._active_tool_anon = 0
                        self._settled = True
                        self._done.set()
                    elif event_type == "error":
                        self._error = event.get("message", "Unknown Pi error")
                    elif event_type == "extension_ui_request":
                        ui_handler = self._on_ui_request

                if ui_handler is not None:
                    try:
                        ui_handler(event)
                    except Exception:
                        logger.debug("Pi UI request handler failed", exc_info=True)

                if callback is not None:
                    try:
                        callback(event)
                    except Exception:
                        logger.debug("Pi event callback failed", exc_info=True)
                        with self._lock:
                            if self._callback is callback:
                                self._callback = None
        except Exception as exc:
            with self._lock:
                self._error = str(exc)
        finally:
            with self._lock:
                self._closed = True
                if not self._settled and not self._error and not self._aborted:
                    self._error = "Pi RPC stream closed before agent settled"
                for ev, _holder in self._pending_requests.values():
                    ev.set()
                self._done.set()

    def signal_abort(self) -> None:
        """Immediately wake any waiter when the prompt is aborted/canceled."""
        with self._lock:
            self._aborted = True
            if not self._error:
                self._error = "canceled"
            self._done.set()

    def wait(
        self,
        timeout: float | None = None,
        *,
        cancel_event: threading.Event | None = None,
        idle_timeout_s: float | None | object = _UNSET,
    ) -> bool:
        if cancel_event is not None and cancel_event.is_set():
            return False
        raw_idle = self._idle_timeout_s if idle_timeout_s is _UNSET else idle_timeout_s
        effective_idle_timeout: float | None = (
            float(raw_idle) if isinstance(raw_idle, (int, float)) and float(raw_idle) > 0 else None
        )
        if timeout is None and effective_idle_timeout is None:
            if cancel_event is None:
                self._done.wait(timeout=None)
                with self._lock:
                    return self._settled
            while True:
                if self._done.wait(timeout=0.05):
                    with self._lock:
                        return self._settled
                if cancel_event.is_set():
                    return False

        # Wall-clock bounded wait with idle-stream stall watchdog.
        # threading.Event.wait runs on the monotonic clock, which freezes during
        # system sleep — a 10-minute timeout would silently span hours (L74).
        # Slice the wait so expiry, system sleep, and silent upstream stalls are
        # re-checked promptly while active tool executions remain exempt.
        wall_start = time.time()
        mono_start = time.monotonic()
        deadline = None if timeout is None else (wall_start + timeout)
        base_slice_cap = 0.05 if cancel_event is not None else 5.0
        while True:
            if cancel_event is not None and cancel_event.is_set():
                return False
            if self._done.is_set():
                with self._lock:
                    return self._settled

            now_wall = time.time()
            now_mono = time.monotonic()
            remaining = None if deadline is None else (deadline - now_wall)

            if remaining is not None and remaining <= 0:
                wall_elapsed = now_wall - wall_start
                mono_elapsed = now_mono - mono_start
                if (wall_elapsed - mono_elapsed) > 30.0:
                    with self._lock:
                        self._sleep_interrupted = True
                return False

            with self._lock:
                has_active_tools = bool(self._active_tool_ids) or self._active_tool_anon > 0
                last_mono = max(self._last_event_mono, mono_start)
                last_wall = max(self._last_event_wall, wall_start)

            idle_remaining: float | None = None
            if effective_idle_timeout is not None and not has_active_tools:
                idle_mono = now_mono - last_mono
                idle_wall = now_wall - last_wall
                if (idle_wall - idle_mono) > 30.0 and idle_wall >= effective_idle_timeout:
                    with self._lock:
                        self._sleep_interrupted = True
                    return False
                if idle_mono >= effective_idle_timeout:
                    if self._done.is_set():
                        with self._lock:
                            return self._settled
                    msg = (
                        f"Pi upstream stream stalled with no events for "
                        f"{idle_mono:.1f}s (idle_timeout_s={effective_idle_timeout:.1f}s)"
                    )
                    with self._lock:
                        self._stalled = True
                        self._stall_error = msg
                        if not self._error:
                            self._error = msg
                    raise TimeoutError(msg)
                idle_remaining = max(0.0, effective_idle_timeout - idle_mono)

            wait_slice = base_slice_cap
            if remaining is not None:
                wait_slice = min(wait_slice, max(remaining, 0.0))
            if idle_remaining is not None:
                wait_slice = min(wait_slice, max(idle_remaining, 0.005))
            if effective_idle_timeout is not None and has_active_tools:
                wait_slice = min(wait_slice, max(min(effective_idle_timeout / 4.0, 1.0), 0.01))

            if self._done.wait(timeout=wait_slice):
                with self._lock:
                    return self._settled

    def wait_settled_after_abort(self, timeout: float = 2.0) -> bool:
        """Wait briefly for Pi to emit ``agent_settled`` after ``clear_queue`` + ``abort``."""
        with self._lock:
            if self._settled:
                return True
            if self._closed:
                return False
            self._done.clear()
        deadline = time.time() + max(timeout, 0.05)
        while True:
            remaining = deadline - time.time()
            if self._done.wait(timeout=min(max(remaining, 0.0), 0.25)):
                with self._lock:
                    return self._settled and not self._closed
            if remaining <= 0:
                return False

    def rearm(self) -> None:
        """Wait for the next settle while keeping this prompt's events."""
        with self._lock:
            self._settled = False
            self._stalled = False
            self._stall_error = None
            self._active_tool_ids.clear()
            self._active_tool_anon = 0
            self._last_event_wall = time.time()
            self._last_event_mono = time.monotonic()
            if not self._closed and not self._aborted:
                self._done.clear()

    def begin_turn(self) -> None:
        """Prepare stream for a new prompt/command with zero sleep overhead."""
        with self._lock:
            self._events.clear()
            self._settled = False
            self._aborted = False
            self._sleep_interrupted = False
            self._stalled = False
            self._stall_error = None
            self._active_tool_ids.clear()
            self._active_tool_anon = 0
            self._last_event_wall = time.time()
            self._last_event_mono = time.monotonic()
            self._error = None
            if self._closed:
                self._error = "Pi RPC stream closed"
                self._done.set()
            else:
                self._done.clear()

    def reset(self) -> None:
        self.begin_turn()

    @property
    def sleep_interrupted(self) -> bool:
        with self._lock:
            return self._sleep_interrupted

    @property
    def stalled(self) -> bool:
        with self._lock:
            return self._stalled

    @property
    def stall_error(self) -> str | None:
        with self._lock:
            return self._stall_error

    @property
    def active_tool_count(self) -> int:
        with self._lock:
            return len(self._active_tool_ids) + self._active_tool_anon

    @property
    def events(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._events)

    @property
    def error(self) -> str | None:
        with self._lock:
            return self._error

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    @property
    def aborted(self) -> bool:
        with self._lock:
            return self._aborted

    def get_output(self) -> str:
        text_deltas: list[str] = []
        final_text: str | None = None

        for event in self.events:
            inner = _extract_message_update_event(event)
            if isinstance(inner, dict) and inner.get("type") == "text_delta":
                delta = inner.get("delta")
                if isinstance(delta, str):
                    text_deltas.append(delta)

            message = _extract_assistant_message(event)
            if not isinstance(message, dict):
                continue
            message_text = _extract_message_text(message)
            if message_text:
                final_text = message_text

        if final_text:
            return final_text.strip()
        if text_deltas:
            return "".join(text_deltas).strip()
        return ""

    def get_thinking_chunks(self) -> list[str]:
        chunks: list[str] = []
        for event in self.events:
            inner = _extract_message_update_event(event)
            if not isinstance(inner, dict):
                continue
            if inner.get("type") == "thinking_delta":
                delta = inner.get("delta")
                if isinstance(delta, str) and delta:
                    chunks.append(delta)
        return chunks

    def get_tool_invocations(self) -> list[dict[str, Any]]:
        invocations: list[dict[str, Any]] = []
        for event in self.events:
            message = event.get("message")
            if isinstance(message, dict):
                invocations.extend(_extract_tool_invocations_from_message(message))
            invocation = _extract_tool_invocation(event)
            if invocation is not None:
                invocations.append(invocation)
        return _dedupe_tool_invocations(invocations)

    def get_usage(self) -> PiUsage:
        input_tokens: int | None = None
        output_tokens: int | None = None
        cache_read_tokens: int | None = None
        cache_write_tokens: int | None = None
        cost_usd: float | None = None

        for event in self.events:
            if event.get("type") != "message_end":
                continue
            message = event.get("message")
            if not isinstance(message, dict) or message.get("role") != "assistant":
                continue
            usage = message.get("usage")
            if not isinstance(usage, dict):
                continue

            value = _extract_usage_int(usage, "input")
            if value is not None:
                input_tokens = (input_tokens or 0) + value
            value = _extract_usage_int(usage, "output")
            if value is not None:
                output_tokens = (output_tokens or 0) + value
            value = _extract_usage_int(usage, "cacheRead")
            if value is not None:
                cache_read_tokens = (cache_read_tokens or 0) + value
            value = _extract_usage_int(usage, "cacheWrite")
            if value is not None:
                cache_write_tokens = (cache_write_tokens or 0) + value

            cost = usage.get("cost")
            if isinstance(cost, dict):
                value = cost.get("total")
                if isinstance(value, (int, float)):
                    cost_usd = (cost_usd or 0.0) + float(value)

        return {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_read_tokens": cache_read_tokens,
            "cache_write_tokens": cache_write_tokens,
            "cost_usd": cost_usd,
        }

    def get_assistant_error(self) -> str | None:
        latest_message: dict[str, Any] | None = None
        for event in self.events:
            message = _extract_assistant_message(event)
            if isinstance(message, dict):
                latest_message = message
        if latest_message is None:
            return None
        if latest_message.get("stopReason") == "error":
            error_message = latest_message.get("errorMessage")
            if isinstance(error_message, str) and error_message:
                return error_message
            return "Pi assistant message ended with stopReason=error"
        return None

    def get_message_metadata(self) -> dict[str, str | None]:
        latest_message: dict[str, Any] | None = None
        for event in self.events:
            message = _extract_assistant_message(event)
            if isinstance(message, dict):
                latest_message = message

        if latest_message is None:
            return {"provider": None, "model": None, "response_id": None, "stop_reason": None}

        provider = latest_message.get("provider")
        model = latest_message.get("model")
        response_id = latest_message.get("responseId")
        stop_reason = latest_message.get("stopReason")
        return {
            "provider": provider if isinstance(provider, str) else None,
            "model": model if isinstance(model, str) else None,
            "response_id": response_id if isinstance(response_id, str) else None,
            "stop_reason": stop_reason if isinstance(stop_reason, str) else None,
        }


class _StderrDrain:
    """Threaded stderr reader to prevent Pi from blocking on a full pipe."""

    def __init__(self, stderr):
        self._stderr = stderr
        self._lines: list[str] = []
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._read_loop, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _read_loop(self) -> None:
        try:
            for raw_line in self._stderr:
                if isinstance(raw_line, (bytes, bytearray)):
                    line = raw_line.decode("utf-8", errors="replace").rstrip()
                else:
                    line = raw_line.rstrip()
                if not line:
                    continue
                with self._lock:
                    self._lines.append(line)
                logger.debug("Pi stderr: %s", line)
        except Exception as exc:
            logger.debug("Pi stderr drain stopped: %s", exc)

    def get_output(self) -> str:
        with self._lock:
            return "\n".join(self._lines)


class PiCycleResult:
    """Result of a single Pi prompt/response cycle."""

    def __init__(
        self,
        status: str,
        output: str,
        thinking: list[str],
        tool_calls: list[dict[str, Any]],
        events: list[dict[str, Any]],
        num_turns: int,
        duration_ms: int,
        input_tokens: int | None,
        output_tokens: int | None,
        cache_read_tokens: int | None,
        cache_write_tokens: int | None,
        cost_usd: float | None,
        provider: str | None,
        response_model: str | None,
        response_id: str | None,
        stop_reason: str | None,
        session_id: str | None = None,
        session_file: str | None = None,
        session_name: str | None = None,
        error: str | None = None,
    ):
        self.status = status
        self.output = output
        self.thinking = thinking
        self.tool_calls = tool_calls
        self.events = events
        self.num_turns = num_turns
        self.duration_ms = duration_ms
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.cache_read_tokens = cache_read_tokens
        self.cache_write_tokens = cache_write_tokens
        self.cost_usd = cost_usd
        self.provider = provider
        self.response_model = response_model
        self.response_id = response_id
        self.stop_reason = stop_reason
        self.session_id = session_id
        self.session_file = session_file
        self.session_name = session_name
        self.error = error

    @property
    def ok(self) -> bool:
        return self.status == "completed"

    def __repr__(self) -> str:
        return (
            f"PiCycleResult(status={self.status!r}, output_len={len(self.output)}, "
            f"tool_calls={len(self.tool_calls)}, duration_ms={self.duration_ms})"
        )
