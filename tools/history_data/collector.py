"""Capture accepted ticks into the history store.

The recorder is a receiver sink: the receiver owns validation and timestamping,
this module owns normalization and persistence. Nothing here evaluates a signal
or opens a trade.
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from typing import Any, Mapping, Optional

from components import receiver
from engines.market.assets import AssetRegistry, default_registry_path
from engines.market.ticks import TickRejected, normalize_tick
from engines.storage.dataset import DatasetWriter

from .models import CaptureConfig

LOGGER = logging.getLogger("iqoption_bot.history_data")


class TickRecorder:
    """Receiver sink that normalizes ticks and writes them to the dataset."""

    def __init__(
        self,
        writer: DatasetWriter,
        *,
        symbol: str,
        registry: AssetRegistry,
        expected_active_id: Optional[Any] = None,
    ) -> None:
        self.writer = writer
        self.symbol = symbol
        self.registry = registry
        self.expected_active_id = expected_active_id
        self.sequence = 0
        self.previous_price = 0.0
        self.counters: Counter[str] = Counter()

    @property
    def stats(self) -> dict[str, int]:
        return dict(self.counters)

    def __call__(self, active_id: Any, payload: Mapping[str, Any]) -> None:
        self.counters["frames"] += 1
        self.sequence += 1
        try:
            tick = normalize_tick(
                active_id,
                payload,
                registry=self.registry,
                symbol=self.symbol,
                expected_active_id=self.expected_active_id,
                sequence=self.sequence,
                previous_price=self.previous_price,
            )
        except TickRejected as exc:
            self.counters[f"rejected_{exc.reason}"] += 1
            return

        self.previous_price = tick.current_price
        written = self.writer.write(
            timestamp_ms=tick.timestamp_ms,
            price=tick.current_price,
            sequence=tick.sequence,
            active_id=active_id,
        )
        self.counters["accepted" if written else "duplicates"] += 1


async def _status_loop(
    config: CaptureConfig,
    recorder: TickRecorder,
    writer: DatasetWriter,
) -> None:
    while True:
        await asyncio.sleep(config.status_seconds)
        stats = recorder.stats
        LOGGER.info(
            "[CAPTURE] frames=%s accepted=%s buffered=%s parts=%s rows=%s",
            stats.get("frames", 0),
            stats.get("accepted", 0),
            writer.buffered_rows,
            len(writer.parts),
            writer.written_rows,
        )


async def run_capture(
    config: CaptureConfig,
    *,
    registry: Optional[AssetRegistry] = None,
    stop: Optional[asyncio.Event] = None,
) -> Counter[str]:
    """Run the receiver and persist ticks until ``stop`` or cancellation."""

    registry = registry or AssetRegistry.load(default_registry_path(config.settings.repo_root))
    writer = DatasetWriter(
        root=config.history_root,
        asset=config.symbol,
        run_id=config.run_id,
        flush_rows=config.flush_rows,
        flush_seconds=config.flush_seconds,
    )
    recorder = TickRecorder(
        writer,
        symbol=config.symbol,
        registry=registry,
        expected_active_id=config.expected_active_id,
    )

    receiver_logger = logging.getLogger("iqoption_receiver")
    previous_level = receiver_logger.level
    receiver_logger.setLevel(logging.WARNING)

    receiver.set_tick_sink(recorder)
    server_task = asyncio.create_task(
        receiver.serve(config.receiver_host, config.receiver_port)
    )
    status_task = asyncio.create_task(_status_loop(config, recorder, writer))
    stopper = asyncio.create_task(stop.wait()) if stop is not None else None

    waiters: set[asyncio.Task[Any]] = {server_task}
    if stopper is not None:
        waiters.add(stopper)

    try:
        await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        if server_task.done() and server_task.exception() is not None:
            raise server_task.exception()  # type: ignore[misc]
    finally:
        for task in (status_task, server_task, stopper):
            if task is not None and not task.done():
                task.cancel()
        for task in (status_task, server_task, stopper):
            if task is not None:
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        receiver.set_tick_sink(None)
        receiver_logger.setLevel(previous_level)
        writer.close()

    return recorder.counters
