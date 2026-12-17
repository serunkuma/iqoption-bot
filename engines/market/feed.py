"""Bridge the IQ tick subscription into the paper runtime's tick queue.

The subscription itself lives in :mod:`iqoption_api.ticks`: this module only
resolves the configured asset, normalizes each event into a ``TickData``, and
keeps the counters the heartbeat and run record report.
"""

from __future__ import annotations

from collections import Counter
from typing import Optional

from engines.market.assets import AssetRegistry, default_registry_path
from engines.market.ticks import TickRejected, normalize_tick
from iqoption_api import IQClient, TickSubscription
from settings import Settings
from engines.contracts import TickData


class FeedClosed(RuntimeError):
    """The tick subscription ended; no further tick can arrive."""


class BridgeFeed:
    """Receive subscribed ticks, filter the configured instrument, emit ticks."""

    def __init__(
        self,
        settings: Settings,
        client: IQClient,
        *,
        registry: Optional[AssetRegistry] = None,
    ) -> None:
        self.settings = settings
        self.client = client
        self.registry = registry or AssetRegistry.load(
            default_registry_path(settings.repo_root)
        )
        self._subscription: Optional[TickSubscription] = None
        self._sequence = 0
        self._previous_price = 0.0
        self._counters: Counter[str] = Counter()

    # -- lifecycle ---------------------------------------------------------

    def open(self) -> None:
        """Subscribe to the configured asset, resolving symbol → active_id."""

        target = self.settings.asset.active_id
        if target is None:
            target = self.settings.asset.symbol
        self._subscription = self.client.subscribe(target, history=0)

    def close(self) -> None:
        if self._subscription is not None:
            self.client.ticks.unsubscribe(self._subscription)
            self._subscription = None

    @property
    def stats(self) -> dict[str, int]:
        counters = dict(self._counters)
        if self._subscription is not None:
            counters.update(
                {f"subscription_{key}": value for key, value in self._subscription.stats.items()}
            )
        counters.update(
            {f"bridge_{key}": value for key, value in self.client.ticks.stats.items()}
        )
        return counters

    def diagnostics(self) -> dict[str, object]:
        """Feed counters plus the candle active_ids observed on the bridge."""

        ticks = getattr(self.client, "ticks", None)
        active_ids = getattr(ticks, "active_ids", None) or {}
        return {
            "stats": self.stats,
            "active_ids": {
                int(active_id): int(count)
                for active_id, count in dict(active_ids).items()
            },
        }

    # -- consumption -------------------------------------------------------

    async def next_tick(self) -> TickData:
        """The next accepted tick. Rejections are counted, not returned."""

        while True:
            if self._subscription is None:
                raise FeedClosed("no tick subscription is open")
            event = await self._subscription.next()
            if event is None:
                raise FeedClosed("the tick subscription closed")

            self._sequence += 1
            payload = dict(event.payload)
            payload["received_at"] = event.received_at
            try:
                tick = normalize_tick(
                    event.active_id,
                    payload,
                    registry=self.registry,
                    symbol=self.settings.asset.symbol,
                    expected_active_id=self.settings.asset.active_id,
                    sequence=self._sequence,
                    previous_price=self._previous_price,
                )
            except TickRejected as exc:
                self._counters[f"rejected_{exc.reason}"] += 1
                continue

            self._previous_price = tick.current_price
            self._counters["accepted"] += 1
            return tick
