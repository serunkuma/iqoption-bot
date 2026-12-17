"""BridgeFeed tests: subscription events become normalized ticks."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from engines.market.assets import AssetRegistry
from engines.market.feed import BridgeFeed, FeedClosed
from iqoption_api import IQClient
from tests.paper_helpers import write_settings


def envelope(payload: dict) -> str:
    return json.dumps(
        {
            "source": "IQ_CAPTURE",
            "direction": "in",
            "payload": json.dumps(payload),
        }
    )


def candle(active_id: int, price: float) -> dict:
    return {"name": "candle-generated", "msg": {"active_id": active_id, "close": price}}


class BridgeFeedTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.settings = write_settings(self.root, active_id=1)
        self.registry = AssetRegistry.from_mapping({"1": "BTCUSD_otc"})
        self.client = IQClient(assets=self.registry)
        self.feed = BridgeFeed(self.settings, self.client, registry=self.registry)

    def tearDown(self) -> None:
        self.feed.close()
        self.client.ticks.stop()
        self._tmp.cleanup()

    def start(self) -> None:
        self.feed.open()
        self.client.ticks.start()

    def push(self, payload: dict) -> None:
        self.client.bridge._handle(envelope(payload))

    async def test_accepts_the_configured_asset(self) -> None:
        self.start()
        self.push(candle(1, 100.5))

        tick = await asyncio.wait_for(self.feed.next_tick(), timeout=1.0)
        self.assertEqual(100.5, tick.current_price)
        self.assertEqual("BTCUSD_otc", tick.asset)
        self.assertEqual(1, tick.sequence)
        self.assertEqual(1, self.feed.stats.get("accepted"))

    async def test_only_the_configured_asset_reaches_the_feed(self) -> None:
        self.start()
        # The subscription filters by active_id, so other instruments never
        # become ticks at all; the bridge still counts what it received.
        self.push(candle(2, 200.0))
        self.push(candle(1, 100.0))

        tick = await asyncio.wait_for(self.feed.next_tick(), timeout=1.0)
        self.assertEqual(100.0, tick.current_price)
        self.assertEqual(1, self.feed.stats.get("accepted"))
        self.assertEqual(2, self.feed.stats.get("bridge_received"))
        self.assertEqual(1, self.feed.stats.get("bridge_delivered"))

    async def test_closed_subscription_ends_the_feed(self) -> None:
        self.start()
        self.feed.close()
        with self.assertRaises(FeedClosed):
            await asyncio.wait_for(self.feed.next_tick(), timeout=1.0)

    async def test_subscription_counters_are_reported(self) -> None:
        self.start()
        self.push(candle(1, 100.0))
        stats = self.feed.stats
        self.assertEqual(1, stats.get("subscription_received"))
        self.assertEqual(1, stats.get("bridge_received"))

    async def test_duplicate_frame_is_dropped_and_counted(self) -> None:
        self.start()
        payload = candle(1, 100.5)
        self.push(payload)
        tick = await asyncio.wait_for(self.feed.next_tick(), timeout=1.0)
        self.assertAlmostEqual(100.5, tick.current_price)

        self.push(payload)
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(self.feed.next_tick(), timeout=0.05)
        stats = self.feed.stats
        self.assertEqual(1, stats.get("accepted"))
        self.assertEqual(1, stats.get("bridge_duplicate"))
        self.assertEqual(1, stats.get("subscription_received"))


if __name__ == "__main__":
    unittest.main()
