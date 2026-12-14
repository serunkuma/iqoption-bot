"""Tick subscriptions: one frame stream, any number of per-asset readers.

The extension already forwards every broker frame to :class:`~.transport.
ExtensionBridge`. A subscription is therefore a **filter and a queue over that
one shared stream**, not a request the broker answers: subscribing to an asset
does not make the page stream it. If the chart is closed, nothing arrives.

Lifecycle::

    client = IQClient()
    await client.connect()
    subscription = client.subscribe("BCHUSD_otc")
    async for tick in subscription:
        ...

Rules carried over from the receiver this replaces:

* only inbound ``candle-generated`` frames are ticks;
* ``received_at`` is stamped locally and is the only event timestamp;
* the broker's ``at`` is kept as ``broker_at`` for staleness only;
* a tick older than :data:`STALE_AFTER_SECONDS` is dropped, because the
  extension replays its queue on reconnect and old prices must not reach the
  signal engine.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections import Counter, deque
from dataclasses import dataclass
from typing import Any, AsyncIterator, Mapping, Optional, Protocol, runtime_checkable

from .transport import ExtensionBridge, payload_dict

LOGGER = logging.getLogger("iqoption_api.ticks")

#: The only frame that carries a live price update for one bar.
CANDLE_FRAME = "candle-generated"

#: A frame whose broker timestamp is older than this is a replay, not a tick.
STALE_AFTER_SECONDS = 5.0

#: Default per-subscription queue depth.
DEFAULT_QUEUE = 4096

#: Payload fields that may name the instrument. Log labels only: the asset
#: identity comes from the registry, never from these.
IDENTITY_FIELDS = (
    "symbol",
    "ticker",
    "asset",
    "asset_name",
    "active_name",
    "instrument",
    "instrument_name",
    "underlying",
    "name",
)

_CLOSED = object()


@runtime_checkable
class AssetResolver(Protocol):
    """Anything that maps a symbol to an ``active_id``.

    ``engines.market.assets.AssetRegistry`` satisfies this. The protocol exists
    so this package never reads the repository's asset catalogue itself.
    """

    def id_for(self, name: str) -> Optional[str]:  # pragma: no cover - protocol
        ...


@dataclass(frozen=True)
class TickEvent:
    """One accepted price update."""

    active_id: int
    price: float
    payload: Mapping[str, Any]
    received_at: float
    broker_at: Optional[float]
    sequence: int

    @property
    def age_seconds(self) -> Optional[float]:
        if self.broker_at is None:
            return None
        return self.received_at - self.broker_at


def format_tick_identity(
    active_id: Any,
    payload: Mapping[str, Any],
    names: Optional[Mapping[str, str]] = None,
) -> str:
    """One-line identity label for logs, using the registry when available."""

    payload_identity = [
        f"{field}={payload[field]}"
        for field in IDENTITY_FIELDS
        if field in payload and isinstance(payload[field], (str, int, float))
    ]
    label = (names or {}).get(str(active_id))
    identity = label or (", ".join(payload_identity) if payload_identity else "unmapped")
    details = (
        f" payload_identity=[{'; '.join(payload_identity)}]"
        if label and payload_identity
        else ""
    )
    return f"asset={identity} active_id={active_id}{details}"


def broker_at_seconds(payload: Mapping[str, Any]) -> Optional[float]:
    """``msg.at`` is nanoseconds since the epoch; ``None`` when absent."""

    raw = payload.get("at")
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        return None
    return raw / 1_000_000_000.0


def parse_candle_tick(data: Mapping[str, Any]) -> Optional[tuple[int, float, Optional[float]]]:
    """``(active_id, price, broker_at)`` from a ``candle-generated`` frame."""

    if data.get("name") != CANDLE_FRAME:
        return None
    message = data.get("msg")
    if not isinstance(message, Mapping):
        return None
    try:
        active_id = int(message["active_id"])
        price = float(message["close"])
    except (KeyError, TypeError, ValueError):
        return None
    if not math.isfinite(price) or price <= 0:
        return None
    return active_id, price, broker_at_seconds(message)


class TickSubscription:
    """A queue of ticks for one asset (or for every asset)."""

    def __init__(
        self,
        active_id: Optional[int] = None,
        *,
        maxsize: int = DEFAULT_QUEUE,
        history: int = 0,
    ) -> None:
        #: ``None`` subscribes to every asset in the stream.
        self.active_id = active_id
        #: Registry name, when the subscriber resolved a symbol.
        self.symbol: Optional[str] = None
        self.closed = False
        self.received = 0
        self.dropped = 0
        self._queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=max(1, int(maxsize)))
        self._history: deque[TickEvent] = deque(maxlen=max(0, int(history)))

    # -- reading -----------------------------------------------------------

    async def next(self, timeout: Optional[float] = None) -> Optional[TickEvent]:
        """The next tick, ``None`` on timeout or after :meth:`close`."""

        try:
            if timeout is None:
                item = await self._queue.get()
            else:
                item = await asyncio.wait_for(self._queue.get(), timeout)
        except asyncio.TimeoutError:
            return None
        if item is _CLOSED:
            return None
        return item

    def __aiter__(self) -> AsyncIterator[TickEvent]:
        return self._iterate()

    async def _iterate(self) -> AsyncIterator[TickEvent]:
        while True:
            tick = await self.next()
            if tick is None:
                return
            yield tick

    @property
    def history(self) -> list[TickEvent]:
        return list(self._history)

    @property
    def stats(self) -> dict[str, int]:
        return {
            "received": self.received,
            "dropped": self.dropped,
            "queued": self._queue.qsize(),
        }

    # -- writing -----------------------------------------------------------

    def deliver(self, tick: TickEvent) -> bool:
        """Enqueue one tick. Drops the oldest when the queue is full."""

        if self.closed:
            return False
        self.received += 1
        if self._history.maxlen:
            self._history.append(tick)
        if self._queue.full():
            try:
                dropped = self._queue.get_nowait()
                self._queue.task_done()
                if dropped is not _CLOSED:
                    self.dropped += 1
            except asyncio.QueueEmpty:  # pragma: no cover - full implies not empty
                pass
        self._queue.put_nowait(tick)
        return True

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        if self._queue.full():
            try:
                self._queue.get_nowait()
                self._queue.task_done()
            except asyncio.QueueEmpty:  # pragma: no cover
                pass
        self._queue.put_nowait(_CLOSED)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        asset = "all" if self.active_id is None else self.active_id
        return f"TickSubscription(asset={asset}, stats={self.stats})"


class TickFeed:
    """Fan one bridge stream out to per-asset subscriptions."""

    def __init__(
        self,
        bridge: ExtensionBridge,
        *,
        stale_after: float = STALE_AFTER_SECONDS,
        names: Optional[Mapping[str, str]] = None,
    ) -> None:
        self.bridge = bridge
        self.stale_after = float(stale_after)
        self.names = dict(names or {})
        self._subscriptions: list[TickSubscription] = []
        self._sequence = 0
        self._counters: Counter[str] = Counter()
        self._by_active_id: Counter[int] = Counter()
        self._attached = False

    # -- lifecycle ---------------------------------------------------------

    @property
    def attached(self) -> bool:
        return self._attached

    def start(self) -> None:
        """Start consuming bridge frames. Call from the event loop thread."""

        if self._attached:
            return
        self.bridge.add_sink(self._on_frame)
        self._attached = True

    def stop(self) -> None:
        if self._attached:
            self.bridge.remove_sink(self._on_frame)
            self._attached = False
        for subscription in list(self._subscriptions):
            subscription.close()
        self._subscriptions.clear()

    def close(self) -> None:
        self.stop()

    # -- subscriptions -----------------------------------------------------

    def subscribe(
        self,
        active_id: Optional[int] = None,
        *,
        maxsize: int = DEFAULT_QUEUE,
        history: int = 0,
        symbol: Optional[str] = None,
    ) -> TickSubscription:
        subscription = TickSubscription(
            None if active_id is None else int(active_id),
            maxsize=maxsize,
            history=history,
        )
        subscription.symbol = symbol
        self._subscriptions.append(subscription)
        return subscription

    def subscribe_all(self, *, maxsize: int = DEFAULT_QUEUE) -> TickSubscription:
        """Every asset in the stream, for discovery."""

        return self.subscribe(None, maxsize=maxsize)

    def unsubscribe(self, subscription: TickSubscription) -> None:
        subscription.close()
        if subscription in self._subscriptions:
            self._subscriptions.remove(subscription)

    @property
    def subscriptions(self) -> list[TickSubscription]:
        return list(self._subscriptions)

    # -- counters ----------------------------------------------------------

    @property
    def stats(self) -> dict[str, int]:
        return dict(self._counters)

    @property
    def active_ids(self) -> dict[int, int]:
        """Ticks accepted per ``active_id``, for discovery output."""

        return dict(self._by_active_id)

    # -- dispatch ----------------------------------------------------------

    def _on_frame(self, envelope: Mapping[str, Any]) -> None:
        if envelope.get("direction") != "in":
            return
        data = payload_dict(envelope)
        if data is None or data.get("name") != CANDLE_FRAME:
            return
        message = data.get("msg")
        if not isinstance(message, Mapping):
            self._counters["malformed"] += 1
            return

        parsed = parse_candle_tick(data)
        if parsed is None:
            self._counters["malformed"] += 1
            return
        active_id, price, broker_at = parsed

        received_at = time.time()
        if broker_at is not None and received_at - broker_at > self.stale_after:
            self._counters["stale"] += 1
            return

        self._counters["received"] += 1
        self._sequence += 1
        tick = TickEvent(
            active_id=active_id,
            price=price,
            payload=dict(message),
            received_at=received_at,
            broker_at=broker_at,
            sequence=self._sequence,
        )
        self._by_active_id[active_id] += 1
        LOGGER.debug(
            "%s price=%s age=%s",
            format_tick_identity(active_id, message, self.names),
            price,
            None if broker_at is None else round(received_at - broker_at, 3),
        )

        for subscription in tuple(self._subscriptions):
            if subscription.active_id is not None and subscription.active_id != active_id:
                continue
            if subscription.deliver(tick):
                self._counters["delivered"] += 1
            else:
                self._counters["dropped"] += 1
