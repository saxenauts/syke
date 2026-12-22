"""Async/sync multi-relay Nostr WebSocket client with NIP-42 auth, pagination, and live push."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Coroutine
from concurrent.futures import Future
from datetime import timedelta
from typing import Any

from nostr_sdk import (
    Client,
    ClientBuilder,
    ClientNotification,
    Event,
    Filter,
    Keys,
    Kind,
    PublicKey,
    RelayUrl,
    ReqTarget,
    SignerAuthenticator,
    Timestamp,
    uniffi_set_event_loop,
)

log = logging.getLogger(__name__)

# NIP-59 fuzzes outer timestamps up to -48h; use 54h lookback (48h + 6h clock skew margin)
GIFT_WRAP_LOOKBACK_S = 54 * 3600


class RelayClient:
    """Thin wrapper around nostr-sdk Client supporting multi-relay failover and NIP-42."""

    def __init__(
        self, keys: Keys, relay_urls: list[str], *, connect_timeout_s: float = 5.0
    ) -> None:
        self.keys = keys
        self.relay_urls = [u.strip() for u in relay_urls if u.strip()]
        self.connect_timeout_s = connect_timeout_s
        self._client: Client | None = None

    async def __aenter__(self) -> RelayClient:
        # Register the active asyncio event loop with UniFFI so Rust background threads
        # can invoke NIP-42 SignerAuthenticator callbacks without RuntimeError.
        uniffi_set_event_loop(asyncio.get_running_loop())
        self._client = ClientBuilder().authenticator(SignerAuthenticator(self.keys)).build()
        for raw in self.relay_urls:
            try:
                await self._client.add_relay(RelayUrl.parse(raw), and_connect=True)
            except Exception as exc:
                log.warning("Failed to add relay %s: %s", raw, exc)
        await self._client.connect(timedelta(seconds=self.connect_timeout_s))
        await asyncio.sleep(0.15)
        return self

    async def __aexit__(self, *_exc: object) -> None:
        if self._client is not None:
            try:
                await self._client.shutdown()
            except Exception:
                pass
            self._client = None

    @property
    def client(self) -> Client:
        if self._client is None:
            raise RuntimeError("RelayClient must be used inside 'async with'")
        return self._client

    async def send_event(self, event: Event) -> tuple[int, dict[str, str]]:
        out = await self.client.send_event(event)
        failed = {str(k): str(v) for k, v in out.failed.items()}
        return len(out.success), failed

    async def fetch_gift_wraps(
        self,
        *,
        for_pubkey_hex: str | None = None,
        since_ts: int | None = None,
        limit: int = 200,
        timeout_s: float = 5.0,
    ) -> list[Event]:
        """Fetch one page of NIP-59 gift wraps (prefer fetch_gift_wraps_paginated for catch-up)."""
        pk = PublicKey.parse(for_pubkey_hex) if for_pubkey_hex else self.keys.public_key()
        flt = Filter().kind(Kind(1059)).pubkey(pk).limit(limit)
        if since_ts is not None and since_ts > 0:
            fuzzed_since = max(0, since_ts - GIFT_WRAP_LOOKBACK_S)
            flt = flt.since(Timestamp.from_secs(fuzzed_since))
        return list(
            await self.client.fetch_events(
                ReqTarget.auto([flt]),
                timedelta(seconds=timeout_s),
            )
        )

    async def fetch_gift_wraps_paginated(
        self,
        *,
        for_pubkey_hex: str | None = None,
        since_ts: int | None = None,
        page_size: int = 200,
        max_pages: int = 10,
        timeout_s: float = 5.0,
    ) -> list[Event]:
        """Paginate backwards via `until` with 54h NIP-59 lookback (>200 events never drop)."""
        pk = PublicKey.parse(for_pubkey_hex) if for_pubkey_hex else self.keys.public_key()
        fuzzed_since = (
            max(0, since_ts - GIFT_WRAP_LOOKBACK_S)
            if since_ts is not None and since_ts > 0
            else None
        )
        seen_ids: set[str] = set()
        collected: list[Event] = []
        until_ts: int | None = None

        for _ in range(max(1, max_pages)):
            flt = Filter().kind(Kind(1059)).pubkey(pk).limit(page_size)
            if fuzzed_since is not None:
                flt = flt.since(Timestamp.from_secs(fuzzed_since))
            if until_ts is not None:
                flt = flt.until(Timestamp.from_secs(until_ts))
            batch = list(
                await self.client.fetch_events(
                    ReqTarget.auto([flt]),
                    timedelta(seconds=timeout_s),
                )
            )
            if not batch:
                break
            oldest_in_batch: int | None = None
            new_in_batch = 0
            for evt in batch:
                eid = evt.id().to_hex()
                ts = int(evt.created_at().as_secs())
                if oldest_in_batch is None or ts < oldest_in_batch:
                    oldest_in_batch = ts
                if eid not in seen_ids:
                    seen_ids.add(eid)
                    collected.append(evt)
                    new_in_batch += 1
            if len(batch) < page_size or new_in_batch == 0 or oldest_in_batch is None:
                break
            next_until = oldest_in_batch - 1
            if next_until <= 0 or (fuzzed_since is not None and next_until < fuzzed_since):
                break
            if until_ts is not None and next_until >= until_ts:
                break
            until_ts = next_until

        return collected

    async def fetch_owner_control_events(
        self,
        *,
        owner_pubkey_hex: str,
        timeout_s: float = 5.0,
    ) -> list[Event]:
        """Fetch owner-signed replaceable roster & revocation events (kind:30078) for Pass-0."""
        owner_pk = PublicKey.parse(owner_pubkey_hex)
        flt = Filter().kind(Kind(30078)).author(owner_pk).limit(100)
        return list(
            await self.client.fetch_events(
                ReqTarget.auto([flt]),
                timedelta(seconds=timeout_s),
            )
        )

    async def subscribe_pairing(self, pubkey_hexes: list[str]):
        """Open a live subscription for ephemeral kind:21059 pairing events and return stream."""
        notifs = _BufferedNotificationStream(self.client.notifications())
        pks = [PublicKey.parse(h) for h in pubkey_hexes]
        flt = Filter().kind(Kind(21059)).pubkeys(pks)
        await self.client.subscribe(ReqTarget.auto([flt]))
        await asyncio.sleep(0.1)
        return notifs

    async def subscribe_inbox(
        self,
        *,
        device_pubkey_hex: str,
        owner_pubkey_hex: str,
        since_ts: int | None = None,
    ):
        """Open one persistent live subscription for NIP-59 gift wraps + owner control events."""
        notifs = _BufferedNotificationStream(self.client.notifications())
        dev_pk = PublicKey.parse(device_pubkey_hex)
        owner_pk = PublicKey.parse(owner_pubkey_hex)

        gw_flt = Filter().kind(Kind(1059)).pubkey(dev_pk).limit(200)
        if since_ts is not None and since_ts > 0:
            gw_flt = gw_flt.since(Timestamp.from_secs(max(0, since_ts - GIFT_WRAP_LOOKBACK_S)))
        ctrl_flt = Filter().kind(Kind(30078)).author(owner_pk).limit(50)

        await self.client.subscribe(ReqTarget.auto([gw_flt, ctrl_flt]))
        await asyncio.sleep(0.1)
        return notifs

    @staticmethod
    async def next_event(notifs, *, timeout_s: float = 2.0) -> Event | None:
        """Read next live Event from a ClientNotificationStream until timeout."""
        deadline = asyncio.get_running_loop().time() + timeout_s
        while True:
            rem = deadline - asyncio.get_running_loop().time()
            if rem <= 0:
                return None
            if isinstance(notifs, _BufferedNotificationStream):
                item = await notifs.next_with_timeout(rem)
                if item is _TIMEOUT_SENTINEL:
                    return None
            else:
                try:
                    item = await asyncio.wait_for(notifs.next(), timeout=rem)
                except TimeoutError:
                    return None
            if item is None:
                return None
            if isinstance(item, ClientNotification.NEW_EVENT):
                return item.event


_TIMEOUT_SENTINEL = object()


class _BufferedNotificationStream:
    """Keep one persistent Rust UniFFI `notifs.next()` task alive across timeouts/cancels.

    Using `asyncio.wait_for(notifs.next(), timeout=...)` cancels the UniFFI future on
    every timeout, which can drop an ephemeral `kind:21059` or live `kind:1059` event
    that arrived on the Tokio side right at the timeout boundary.
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self._pending: asyncio.Task[Any] | None = None

    async def next_with_timeout(self, timeout_s: float) -> Any:
        if self._pending is None:
            self._pending = asyncio.ensure_future(self._inner.next())
        done, _ = await asyncio.wait({self._pending}, timeout=timeout_s)
        if not done:
            return _TIMEOUT_SENTINEL
        task = self._pending
        self._pending = None
        return task.result()

    async def next(self) -> Any:
        return await self._inner.next()


_NOSTR_LOOP_LOCK = threading.Lock()
_NOSTR_LOOP: asyncio.AbstractEventLoop | None = None
_NOSTR_LOOP_THREAD: threading.Thread | None = None


def get_nostr_loop() -> asyncio.AbstractEventLoop:
    """Return the single process-wide asyncio event loop for all nostr-sdk UniFFI calls.

    UniFFI's Python async bindings store one process-global event loop via
    ``uniffi_set_event_loop()``. Running nostr-sdk coroutines on more than one
    event loop in the same process causes ``got Future attached to a different loop``
    crashes across concurrent callers (e.g. ``SykeNetRuntime`` + local web pairing).
    """
    global _NOSTR_LOOP, _NOSTR_LOOP_THREAD
    with _NOSTR_LOOP_LOCK:
        if (
            _NOSTR_LOOP is not None
            and not _NOSTR_LOOP.is_closed()
            and _NOSTR_LOOP_THREAD is not None
            and _NOSTR_LOOP_THREAD.is_alive()
        ):
            return _NOSTR_LOOP

        ready = threading.Event()
        started_loop: list[asyncio.AbstractEventLoop] = []

        def _run_forever() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            uniffi_set_event_loop(loop)
            started_loop.append(loop)
            loop.call_soon(ready.set)
            try:
                loop.run_forever()
            finally:
                try:
                    loop.close()
                except Exception:
                    pass

        thread = threading.Thread(
            target=_run_forever,
            name="syke-nostr-loop",
            daemon=True,
        )
        thread.start()
        if not ready.wait(timeout=5.0) or not started_loop:
            raise RuntimeError("Failed to start shared Nostr asyncio event loop")
        _NOSTR_LOOP = started_loop[0]
        _NOSTR_LOOP_THREAD = thread
        return _NOSTR_LOOP


def submit_nostr_coro[T](coro: Coroutine[Any, Any, T]) -> Future[T]:
    """Schedule a coroutine onto the shared Nostr event loop and return its Future."""
    loop = get_nostr_loop()

    async def _bound() -> T:
        # Re-bind UniFFI in case an isolated test ran its own asyncio.run() earlier.
        uniffi_set_event_loop(asyncio.get_running_loop())
        return await coro

    return asyncio.run_coroutine_threadsafe(_bound(), loop)


def run_async[T](coro: Coroutine[Any, Any, T]) -> T:
    """Run an async Nostr coroutine safely on the single shared process-wide event loop."""
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is not None and running is _NOSTR_LOOP:
        coro.close()
        raise RuntimeError("run_async() cannot be called from inside the Nostr event loop thread")
    fut = submit_nostr_coro(coro)
    try:
        return fut.result()
    except KeyboardInterrupt:
        fut.cancel()
        try:
            fut.result(timeout=2.0)
        except Exception:
            pass
        raise
