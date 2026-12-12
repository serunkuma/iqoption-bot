"""Receiver feed and active_id filtering tests."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from components import receiver
from iqoption_bot.engines.market.feed import ReceiverFeed
from tests.paper_helpers import write_settings


class ReceiverFeedTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.settings = write_settings(self.root, active_id=1)

    def tearDown(self) -> None:
        receiver.set_tick_sink(None)
        self._tmp.cleanup()

    def test_accepts_configured_asset_and_rejects_others(self) -> None:
        async def run() -> None:
            feed = ReceiverFeed(self.settings)
            feed.install()
            try:
                receiver.accept_frame(
                    json.dumps(
                        {
                            "name": "candle-generated",
                            "msg": {
                                "active_id": 1,
                                "close": 100.5,
                                "received_at": "2026-12-12T12:00:00+00:00",
                            },
                        }
                    )
                )
                tick = await asyncio.wait_for(feed.next_tick(), timeout=1.0)
                self.assertIsNotNone(tick)
                self.assertEqual(100.5, tick.current_price)
                self.assertEqual("BTCUSD_otc", tick.asset)

                receiver.accept_frame(
                    json.dumps(
                        {
                            "name": "candle-generated",
                            "msg": {
                                "active_id": 2,
                                "close": 200.0,
                                "received_at": "2026-12-12T12:00:01+00:00",
                            },
                        }
                    )
                )
                self.assertIsNone(await asyncio.wait_for(feed.next_tick(), timeout=1.0))
                self.assertEqual(1, feed.stats.get("rejected_other_active_id"))
            finally:
                feed.close()

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
