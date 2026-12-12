"""Bridge the IQ receiver sink into an async tick queue."""

from __future__ import annotations

import asyncio
from collections import Counter
from typing import Any, Mapping, Optional

from components import receiver
from engines.market.assets import AssetRegistry, default_registry_path
from engines.market.ticks import TickRejected, normalize_tick
from settings import Settings
from pocket_core.contracts import TickData


class ReceiverFeed:
    """Receive raw frames, filter the configured instrument, and emit ticks."""

    def __init__(
        self,
        settings: Settings,
        *,
        registry: Optional[AssetRegistry] = None,
        max_queue: int = 4096,
    ) -> None:
        self.settings = settings
        self.registry = registry or AssetRegistry.load(
            default_registry_path(settings.repo_root)
        )
        self._queue: asyncio.Queue[tuple[Any, Mapping[str, Any]]] = asyncio.Queue(
            maxsize=max_queue
        )
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._sequence = 0
        self._previous_price = 0.0
        self._counters: Counter[str] = Counter()

    def install(self) -> None:
        self._loop = asyncio.get_running_loop()
        receiver.set_tick_sink(self._sink)

    def close(self) -> None:
        receiver.set_tick_sink(None)
        self._loop = None

    @property
    def stats(self) -> dict[str, int]:
        return dict(self._counters)

    def _sink(self, active_id: Any, payload: dict[str, Any]) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        loop.call_soon_threadsafe(self._enqueue, active_id, dict(payload))

    def _enqueue(self, active_id: Any, payload: Mapping[str, Any]) -> None:
        self._counters["received"] += 1
        if self._queue.full():
            try:
                self._queue.get_nowait()
                self._queue.task_done()
            except asyncio.QueueEmpty:
                pass
            self._counters["dropped"] += 1
        self._queue.put_nowait((active_id, payload))

    async def next_tick(self) -> Optional[TickData]:
        active_id, payload = await self._queue.get()
        try:
            self._sequence += 1
            tick = normalize_tick(
                active_id,
                payload,
                registry=self.registry,
                symbol=self.settings.asset.symbol,
                expected_active_id=self.settings.asset.active_id,
                sequence=self._sequence,
                previous_price=self._previous_price,
            )
        except TickRejected as exc:
            self._counters[f"rejected_{exc.reason}"] += 1
            return None
        finally:
            self._queue.task_done()
        self._previous_price = tick.current_price
        self._counters["accepted"] += 1
        return tick
