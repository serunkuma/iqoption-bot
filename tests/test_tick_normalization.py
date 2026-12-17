"""Tick normalization tests: identity is the asset name, not the numeric id."""

from __future__ import annotations

import unittest
from datetime import datetime

from engines.market.assets import AssetInfo, AssetRegistry
from engines.market.ticks import TickRejected, normalize_tick, parse_received_at

SYMBOL = "BTCUSD_otc"


def registry(*pairs: tuple[str, str]) -> AssetRegistry:
    return AssetRegistry(AssetInfo(active_id=key, name=name) for key, name in pairs)


class TickNormalizationTest(unittest.TestCase):
    def test_normalizes_received_at(self) -> None:
        tick = normalize_tick(
            7,
            {"close": "101.5", "received_at": "2026-12-12T12:00:00+00:00"},
            registry=AssetRegistry.empty(),
            symbol=SYMBOL,
            expected_active_id=7,
            sequence=3,
            previous_price=100.0,
        )
        self.assertEqual(101.5, tick.current_price)
        self.assertEqual(SYMBOL, tick.asset)
        self.assertEqual(3, tick.sequence)
        self.assertEqual(100.0, tick.previous_price)
        expected_ms = int(
            datetime.fromisoformat("2026-12-12T12:00:00+00:00").timestamp() * 1000
        )
        self.assertEqual(expected_ms, tick.timestamp_ms)

    def test_registry_resolves_the_name(self) -> None:
        tick = normalize_tick(
            7,
            {"close": 100, "received_at": 1.0},
            registry=registry(("7", SYMBOL)),
            symbol=SYMBOL,
            sequence=1,
        )
        self.assertEqual(SYMBOL, tick.asset)

    def test_registry_wins_over_a_disagreeing_expected_id(self) -> None:
        # The catalogue says id 7 is BTCUSD_otc, so it is accepted even though a
        # stale expected id points at 8.
        tick = normalize_tick(
            7,
            {"close": 100, "received_at": 1.0},
            registry=registry(("7", SYMBOL)),
            symbol=SYMBOL,
            expected_active_id=8,
            sequence=1,
        )
        self.assertEqual(SYMBOL, tick.asset)

    def test_other_asset_is_rejected(self) -> None:
        with self.assertRaises(TickRejected) as ctx:
            normalize_tick(
                8,
                {"close": 100, "received_at": 1.0},
                registry=registry(("8", "EURUSD_otc")),
                symbol=SYMBOL,
                sequence=1,
            )
        self.assertEqual("asset_mismatch", ctx.exception.reason)

    def test_unknown_id_without_expected_id_is_unresolved(self) -> None:
        with self.assertRaises(TickRejected) as ctx:
            normalize_tick(
                9,
                {"close": 100, "received_at": 1.0},
                registry=registry(("7", SYMBOL)),
                symbol=SYMBOL,
                sequence=1,
            )
        self.assertEqual("asset_unresolved", ctx.exception.reason)

    def test_empty_registry_without_expected_id_is_unresolved(self) -> None:
        with self.assertRaises(TickRejected) as ctx:
            normalize_tick(
                7,
                {"close": 100, "received_at": 1.0},
                registry=AssetRegistry.empty(),
                symbol=SYMBOL,
                sequence=1,
            )
        self.assertEqual("asset_unresolved", ctx.exception.reason)

    def test_unknown_id_falls_back_to_expected_id(self) -> None:
        tick = normalize_tick(
            7,
            {"close": 100, "received_at": 1.0},
            registry=registry(("9", "EURUSD_otc")),
            symbol=SYMBOL,
            expected_active_id=7,
            sequence=1,
        )
        self.assertEqual(SYMBOL, tick.asset)

    def test_fallback_rejects_a_different_id(self) -> None:
        with self.assertRaises(TickRejected) as ctx:
            normalize_tick(
                8,
                {"close": 100, "received_at": 1.0},
                registry=registry(("9", "EURUSD_otc")),
                symbol=SYMBOL,
                expected_active_id=7,
                sequence=1,
            )
        self.assertEqual("other_active_id", ctx.exception.reason)

    def test_name_match_is_case_insensitive(self) -> None:
        tick = normalize_tick(
            7,
            {"close": 100, "received_at": 1.0},
            registry=registry(("7", "btcusd_otc")),
            symbol="BTCUSD_otc",
            sequence=1,
        )
        self.assertEqual("btcusd_otc", tick.asset)

    def test_configured_lane_alias_accepts_matching_pinned_id(self) -> None:
        tick = normalize_tick(
            1471,
            {"close": 100, "received_at": 1.0},
            registry=registry(("1471", "USNDAQ100:N")),
            symbol="US100_N",
            expected_active_id=1471,
            sequence=1,
        )
        self.assertEqual("US100_N", tick.asset)

    def test_bad_price_rejected(self) -> None:
        with self.assertRaises(TickRejected) as ctx:
            normalize_tick(
                7,
                {"close": "nan", "received_at": 1.0},
                registry=AssetRegistry.empty(),
                symbol=SYMBOL,
                expected_active_id=7,
                sequence=1,
            )
        self.assertEqual("invalid_price", ctx.exception.reason)

    def test_missing_timestamp_rejected(self) -> None:
        with self.assertRaises(TickRejected) as ctx:
            normalize_tick(
                7,
                {"close": 100},
                registry=AssetRegistry.empty(),
                symbol=SYMBOL,
                expected_active_id=7,
                sequence=1,
            )
        self.assertEqual("missing_received_at", ctx.exception.reason)

    def test_numeric_received_at(self) -> None:
        self.assertEqual(123.5, parse_received_at(123.5))

    def test_z_timestamp_parses(self) -> None:
        self.assertGreater(parse_received_at("2026-12-12T12:00:00Z"), 0)

    def test_rejects_non_positive_price(self) -> None:
        with self.assertRaises(TickRejected):
            normalize_tick(
                7,
                {"close": 0, "received_at": 1.0},
                registry=AssetRegistry.empty(),
                symbol=SYMBOL,
                expected_active_id=7,
                sequence=1,
            )


if __name__ == "__main__":
    unittest.main()
