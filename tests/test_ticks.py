"""Tick subscription tests: one bridge stream, any number of readers."""

from __future__ import annotations

import json
import time
import unittest

from engines.market.assets import AssetRegistry
from iqoption_api import IQClient, TickFeed
from iqoption_api.errors import UnresolvedAsset
from iqoption_api.ticks import CANDLE_FRAME, format_tick_identity, parse_candle_tick

ACTIVE_ID = 2148


def envelope(payload: dict, direction: str = "in") -> str:
    """One capture envelope, exactly as the extension sends it."""

    return json.dumps(
        {
            "source": "IQ_CAPTURE",
            "direction": direction,
            "payload": json.dumps(payload),
        }
    )


def candle(
    active_id: int,
    price: float,
    *,
    at: float | None = None,
    name: str = CANDLE_FRAME,
) -> dict:
    message: dict = {"active_id": active_id, "close": price}
    if at is not None:
        message["at"] = int(at * 1_000_000_000)
    return {"name": name, "msg": message}


class TickSubscriptionTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.client = IQClient()
        self.feed = self.client.ticks
        self.feed.start()

    def tearDown(self) -> None:
        self.feed.stop()

    def push(self, payload: dict, direction: str = "in") -> None:
        self.client.bridge._handle(envelope(payload, direction))

    def push_from(self, payload: dict, client_id: int) -> None:
        self.client.bridge._handle(envelope(payload), client_id=client_id)

    async def test_same_frame_from_two_clients_is_delivered_once(self) -> None:
        subscription = self.feed.subscribe(ACTIVE_ID)
        at_ns = int((time.time() - 1.0) * 1_000_000_000)
        frame = {
            "name": CANDLE_FRAME,
            "msg": {"active_id": ACTIVE_ID, "close": 186.5, "at": at_ns},
        }
        self.push_from(frame, 1)
        self.push_from(frame, 2)

        event = await subscription.next(timeout=0.5)
        assert event is not None
        self.assertAlmostEqual(186.5, event.price)
        self.assertEqual(1, event.sequence)
        self.assertIsNone(await subscription.next(timeout=0.05))
        self.assertEqual(1, subscription.stats["received"])
        self.assertEqual(1, self.feed.stats["duplicate"])
        self.assertEqual(1, self.feed.active_ids[ACTIVE_ID])

    async def test_three_clients_streaming_one_asset_deliver_one_tick(self) -> None:
        subscription = self.feed.subscribe(ACTIVE_ID)
        at_ns = int((time.time() - 1.0) * 1_000_000_000)
        frame = {
            "name": CANDLE_FRAME,
            "msg": {"active_id": ACTIVE_ID, "close": 186.5, "at": at_ns},
        }
        for client_id in (1, 2, 3):
            self.push_from(frame, client_id)

        event = await subscription.next(timeout=0.5)
        assert event is not None
        self.assertIsNone(await subscription.next(timeout=0.05))
        self.assertEqual(2, self.feed.stats["duplicate"])
        self.assertEqual(3, self.feed.stats["received"])

    async def test_same_price_with_new_broker_time_is_preserved(self) -> None:
        subscription = self.feed.subscribe(ACTIVE_ID)
        base_ns = int((time.time() - 2.0) * 1_000_000_000)
        first = {
            "name": CANDLE_FRAME,
            "msg": {"active_id": ACTIVE_ID, "close": 186.5, "at": base_ns},
        }
        second = {
            "name": CANDLE_FRAME,
            "msg": {
                "active_id": ACTIVE_ID,
                "close": 186.5,
                "at": base_ns + 1_000_000_000,
            },
        }
        self.push_from(first, 1)
        self.push_from(second, 1)

        one = await subscription.next(timeout=0.5)
        two = await subscription.next(timeout=0.5)
        assert one is not None and two is not None
        self.assertEqual(1, one.sequence)
        self.assertEqual(2, two.sequence)
        self.assertEqual(0, self.feed.stats["duplicate"])

    async def test_duplicate_suppression_is_scoped_to_asset(self) -> None:
        first = self.feed.subscribe(ACTIVE_ID)
        second = self.feed.subscribe(1)
        at_ns = int((time.time() - 1.0) * 1_000_000_000)
        for active_id, subscription in ((ACTIVE_ID, first), (1, second)):
            frame = {
                "name": CANDLE_FRAME,
                "msg": {"active_id": active_id, "close": 10.0, "at": at_ns},
            }
            self.push_from(frame, 1)
            self.push_from(frame, 2)
            event = await subscription.next(timeout=0.5)
            assert event is not None
            self.assertEqual(active_id, event.active_id)
        self.assertEqual(2, self.feed.stats["duplicate"])

    async def test_duplicate_without_broker_time_uses_payload_identity(self) -> None:
        subscription = self.feed.subscribe(ACTIVE_ID)
        frame = candle(ACTIVE_ID, 186.5)
        self.push_from(frame, 1)
        self.push_from(frame, 2)

        event = await subscription.next(timeout=0.5)
        assert event is not None
        self.assertIsNone(await subscription.next(timeout=0.05))
        self.assertEqual(1, subscription.stats["received"])
        self.assertEqual(1, self.feed.stats["duplicate"])

    async def test_delayed_duplicate_copies_do_not_enter_the_tick_path(self) -> None:
        subscription = self.feed.subscribe(ACTIVE_ID)
        base_ns = int((time.time() - 3.0) * 1_000_000_000)
        unique = [100.0, 100.5, 100.2, 101.0, 100.8]
        frames = []
        for index, price in enumerate(unique):
            frame = {
                "name": CANDLE_FRAME,
                "msg": {
                    "active_id": ACTIVE_ID,
                    "close": price,
                    "at": base_ns + index * 1_000_000_000,
                },
            }
            frames.append(frame)
            self.push_from(frame, 1)
        # A second tab lags and replays the earlier frames out of order.
        for frame in frames[1:4]:
            self.push_from(frame, 2)

        received = []
        while len(received) < len(unique):
            event = await subscription.next(timeout=0.5)
            assert event is not None
            received.append(event)
        self.assertEqual(unique, [event.price for event in received])
        self.assertEqual([1, 2, 3, 4, 5], [event.sequence for event in received])
        self.assertIsNone(await subscription.next(timeout=0.05))
        self.assertEqual(3, self.feed.stats["duplicate"])

    async def test_two_assets_stream_independently(self) -> None:
        first = self.feed.subscribe(ACTIVE_ID)
        second = self.feed.subscribe(1)
        the_third = self.feed.subscribe(3)

        self.push(candle(ACTIVE_ID, 186.5))
        self.push(candle(1, 1.099))
        self.push(candle(999, 5.0))

        event = await first.next(timeout=0.5)
        assert event is not None
        self.assertEqual(ACTIVE_ID, event.active_id)
        self.assertAlmostEqual(186.5, event.price)
        self.assertEqual(1, first.stats["received"])

        other = await second.next(timeout=0.5)
        assert other is not None
        self.assertEqual(1, other.active_id)
        self.assertAlmostEqual(1.099, other.price)

        # The wildcard-free third subscription saw nothing.
        self.assertEqual(0, the_third.stats["received"])
        self.assertIsNone(await the_third.next(timeout=0.05))

    async def test_subscribe_all_sees_every_asset(self) -> None:
        subscription = self.feed.subscribe_all()
        self.push(candle(ACTIVE_ID, 186.5))
        self.push(candle(1, 1.099))

        seen = [await subscription.next(timeout=0.5) for _ in range(2)]
        self.assertEqual([ACTIVE_ID, 1], [event.active_id for event in seen if event])
        self.assertEqual({ACTIVE_ID: 1, 1: 1}, self.feed.active_ids)

    async def test_local_receipt_time_is_the_event_timestamp(self) -> None:
        subscription = self.feed.subscribe(ACTIVE_ID)
        started = time.time()
        self.push(candle(ACTIVE_ID, 186.5, at=started - 1.0))

        event = await subscription.next(timeout=0.5)
        assert event is not None
        self.assertGreaterEqual(event.received_at, started)
        self.assertAlmostEqual(started - 1.0, event.broker_at, delta=0.1)
        self.assertLess(event.age_seconds, 2.5)

    async def test_a_replayed_frame_is_dropped_as_stale(self) -> None:
        subscription = self.feed.subscribe(ACTIVE_ID)
        self.push(candle(ACTIVE_ID, 186.5, at=time.time() - 60.0))

        self.assertIsNone(await subscription.next(timeout=0.1))
        self.assertEqual(0, subscription.stats["received"])
        self.assertEqual(1, self.feed.stats["stale"])

    async def test_frames_without_a_broker_time_are_always_fresh(self) -> None:
        subscription = self.feed.subscribe(ACTIVE_ID)
        self.push(candle(ACTIVE_ID, 186.5))
        event = await subscription.next(timeout=0.5)
        assert event is not None
        self.assertIsNone(event.broker_at)

    async def test_outbound_frames_are_not_ticks(self) -> None:
        subscription = self.feed.subscribe(ACTIVE_ID)
        self.push(candle(ACTIVE_ID, 186.5), direction="out")
        self.assertIsNone(await subscription.next(timeout=0.1))

    async def test_other_frames_and_malformed_candles_are_ignored(self) -> None:
        subscription = self.feed.subscribe(ACTIVE_ID)
        self.push({"name": "candles", "msg": {"active_id": ACTIVE_ID}})
        self.push({"name": CANDLE_FRAME, "msg": {"active_id": ACTIVE_ID}})
        self.push({"name": CANDLE_FRAME, "msg": {"active_id": ACTIVE_ID, "close": 0}})

        self.assertIsNone(await subscription.next(timeout=0.1))
        self.assertEqual(2, self.feed.stats["malformed"])
        self.assertEqual(0, subscription.stats["received"])

    async def test_close_ends_the_iterator(self) -> None:
        subscription = self.feed.subscribe(ACTIVE_ID)
        subscription.close()
        collected = [event async for event in subscription]
        self.assertEqual([], collected)
        self.assertTrue(subscription.closed)

    async def test_a_full_queue_drops_the_oldest_tick(self) -> None:
        subscription = self.feed.subscribe(ACTIVE_ID, maxsize=1)
        for price in (1.0, 2.0, 3.0):
            self.push(candle(ACTIVE_ID, price))

        event = await subscription.next(timeout=0.5)
        assert event is not None
        self.assertAlmostEqual(3.0, event.price)
        self.assertEqual(2, subscription.dropped)

    async def test_history_keeps_the_most_recent_events(self) -> None:
        subscription = self.feed.subscribe(ACTIVE_ID, history=2)
        for price in (1.0, 2.0, 3.0):
            self.push(candle(ACTIVE_ID, price))

        self.assertEqual([2.0, 3.0], [event.price for event in subscription.history])

    async def test_stop_closes_every_subscription(self) -> None:
        subscription = self.feed.subscribe(ACTIVE_ID)
        self.feed.stop()
        self.assertTrue(subscription.closed)
        self.assertFalse(self.feed.attached)
        self.assertIsNone(await subscription.next(timeout=0.05))


class SubscribeTargetTest(unittest.IsolatedAsyncioTestCase):
    def test_active_id_and_numeric_string(self) -> None:
        client = IQClient()
        self.assertEqual(ACTIVE_ID, client.subscribe(ACTIVE_ID).active_id)
        self.assertEqual(ACTIVE_ID, client.subscribe(str(ACTIVE_ID)).active_id)
        client.ticks.stop()

    def test_symbol_resolves_through_the_injected_registry(self) -> None:
        registry = AssetRegistry.from_mapping({"2148": "BCHUSD-OTC"})
        client = IQClient(assets=registry)
        subscription = client.subscribe("BCHUSD_otc")
        self.assertEqual(ACTIVE_ID, subscription.active_id)
        self.assertEqual("BCHUSD-OTC", subscription.symbol)
        client.ticks.stop()

    def test_symbol_without_a_resolver_is_refused(self) -> None:
        client = IQClient()
        with self.assertRaises(UnresolvedAsset):
            client.subscribe("BCHUSD_otc")
        client.ticks.stop()

    def test_unknown_symbol_is_refused(self) -> None:
        client = IQClient(assets=AssetRegistry.from_mapping({"2148": "BCHUSD-OTC"}))
        with self.assertRaises(UnresolvedAsset):
            client.subscribe("EURUSD_otc")
        client.ticks.stop()

    def test_subscribe_all_is_the_wildcard(self) -> None:
        client = IQClient()
        self.assertIsNone(client.subscribe_all().active_id)
        client.ticks.stop()


class TickParsingTest(unittest.TestCase):
    def test_candle_frame_yields_a_tick(self) -> None:
        self.assertEqual(
            (ACTIVE_ID, 186.5, 1797103874.0),
            parse_candle_tick(
                {
                    "name": CANDLE_FRAME,
                    "msg": {
                        "active_id": ACTIVE_ID,
                        "close": 186.5,
                        "at": 1797103874000000000,
                    },
                }
            ),
        )

    def test_tick_stream_frames_are_not_candle_ticks(self) -> None:
        # Widening the allowlist is a separate decision; it must not change
        # what the paper lane consumes.
        self.assertIsNone(
            parse_candle_tick(
                {"name": "candles-generated", "msg": {"active_id": ACTIVE_ID, "value": 1.0}}
            )
        )

    def test_identity_label_prefers_the_registry(self) -> None:
        payload = {"active_id": 12, "symbol": "USDJPY"}
        self.assertEqual(
            "asset=symbol=USDJPY active_id=12",
            format_tick_identity(12, payload, {}),
        )
        self.assertEqual(
            "asset=EUR/USD active_id=12 payload_identity=[symbol=USDJPY]",
            format_tick_identity(12, payload, {"12": "EUR/USD"}),
        )


if __name__ == "__main__":
    unittest.main()
