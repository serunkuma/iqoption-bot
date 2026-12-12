"""Tick normalization tests."""

from __future__ import annotations

import unittest
from datetime import datetime

from iqoption_bot.engines.market.ticks import (
    TickRejected,
    normalize_tick,
    parse_received_at,
)


class TickNormalizationTest(unittest.TestCase):
    def test_normalizes_received_at(self) -> None:
        tick = normalize_tick(
            7,
            {"close": "101.5", "received_at": "2026-12-12T12:00:00+00:00"},
            expected_active_id=7,
            pocket_asset="BTCUSD_otc",
            sequence=3,
            previous_price=100.0,
        )
        self.assertEqual(101.5, tick.current_price)
        self.assertEqual("BTCUSD_otc", tick.asset)
        self.assertEqual(3, tick.sequence)
        self.assertEqual(100.0, tick.previous_price)
        expected_ms = int(
            datetime.fromisoformat("2026-12-12T12:00:00+00:00").timestamp() * 1000
        )
        self.assertEqual(expected_ms, tick.timestamp_ms)

    def test_numeric_received_at(self) -> None:
        self.assertEqual(123.5, parse_received_at(123.5))

    def test_wrong_active_id_rejected(self) -> None:
        with self.assertRaises(TickRejected) as ctx:
            normalize_tick(
                8,
                {"close": 100, "received_at": 1.0},
                expected_active_id=7,
                pocket_asset="BTCUSD_otc",
                sequence=1,
            )
        self.assertEqual("other_active_id", ctx.exception.reason)

    def test_missing_active_id_rejected(self) -> None:
        with self.assertRaises(TickRejected) as ctx:
            normalize_tick(
                7,
                {"close": 100, "received_at": 1.0},
                expected_active_id=None,
                pocket_asset="BTCUSD_otc",
                sequence=1,
            )
        self.assertEqual("active_id_not_configured", ctx.exception.reason)

    def test_bad_price_rejected(self) -> None:
        with self.assertRaises(TickRejected) as ctx:
            normalize_tick(
                7,
                {"close": "nan", "received_at": 1.0},
                expected_active_id=7,
                pocket_asset="BTCUSD_otc",
                sequence=1,
            )
        self.assertEqual("invalid_price", ctx.exception.reason)

    def test_missing_timestamp_rejected(self) -> None:
        with self.assertRaises(TickRejected) as ctx:
            normalize_tick(
                7,
                {"close": 100},
                expected_active_id=7,
                pocket_asset="BTCUSD_otc",
                sequence=1,
            )
        self.assertEqual("missing_received_at", ctx.exception.reason)

    def test_z_timestamp_parses(self) -> None:
        self.assertGreater(parse_received_at("2026-12-12T12:00:00Z"), 0)


if __name__ == "__main__":
    unittest.main()
