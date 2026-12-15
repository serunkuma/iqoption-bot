"""Causal 5-tick path feature layer tests."""

from __future__ import annotations

import math
import unittest

from engines.signal.event_driven.filter_features import (
    FILTER_FEATURES,
    FILTER_FEATURE_SCHEMA_VERSION,
    FilterFeatureBuilder,
)
from engines.signal.event_driven.path_features import (
    MODEL_FEATURE_NAMES,
    PATH_MODEL_FEATURE_SCHEMA_VERSION,
    build_model_features,
    pre_trigger_path,
)
from engines.data.candles import MarketWindow, PriceTick


def _ticks(prices, start=100.0):
    return [
        {"timestamp": start + index, "price": price}
        for index, price in enumerate(prices)
    ]


class PathFeatureTest(unittest.TestCase):
    def _features(self, prices, *, side, event_direction, reading, trigger="high_3"):
        return build_model_features(
            _ticks(prices),
            side=side,
            event_direction=event_direction,
            event_id=4,
            reading=reading,
            trigger_level=trigger,
            zone_3=5.0,
            atr3=1.0,
            atr7=2.0,
            range3=3.0,
        )

    def test_feature_vector_is_complete_and_finite(self) -> None:
        features = self._features([100, 100.2, 100.4, 100.6, 100.8], side=1, event_direction=1, reading="continuation")
        self.assertEqual(list(MODEL_FEATURE_NAMES), list(features.keys()))
        self.assertTrue(all(math.isfinite(float(value)) for value in features.values()))
        self.assertIn("zone_3", features)
        self.assertEqual(1.0, features["event_id_4"])
        self.assertEqual(1.0, features["reading_continuation"])
        self.assertEqual(1.0, features["side_call"])
        self.assertEqual(1.0, features["trigger_high_3"])
        self.assertEqual(0.0, features["event_id_1"])
        self.assertEqual(5, int(features["path_ticks_used"]))

    def test_favorable_and_approach_orientation(self) -> None:
        rising = self._features([100, 100.2, 100.4, 100.6, 100.8], side=-1, event_direction=1, reading="rotation")
        self.assertLess(rising["path_favorable_3_atr3"], 0.0)
        self.assertGreater(rising["path_approach_3_atr3"], 0.0)
        # Normalization variants keep the same sign.
        self.assertGreater(rising["path_approach_3_atr7"], 0.0)
        self.assertGreater(rising["path_approach_3_range3"], 0.0)

        continuation = self._features([100, 100.2, 100.4, 100.6, 100.8], side=1, event_direction=1, reading="continuation")
        self.assertGreater(continuation["path_favorable_3_atr3"], 0.0)
        self.assertGreater(continuation["path_approach_3_atr3"], 0.0)

    def test_causal_path_excludes_trigger_and_future_ticks(self) -> None:
        from engines.data.candles import CandleSnapshot
        from tests.event_helpers import make_candles, make_window

        candles = make_candles(8, ticks_per_candle=20)
        window = make_window(
            candles,
            forming_prices=[101.0, 101.1, 101.2, 101.3, 101.4],
        )
        event_timestamp = float(window.event_timestamp)
        trigger_time = float(window.forming_ticks[-1].timestamp)
        # Make the trigger tick the latest forming tick timestamp.
        path = pre_trigger_path(window, trigger_time, max_ticks=5)
        self.assertEqual(5, len(path))
        self.assertTrue(all(tick.timestamp < trigger_time for tick in path))
        self.assertEqual(
            sorted(tick.timestamp for tick in path),
            [tick.timestamp for tick in path],
        )
        self.assertNotIn(trigger_time, [tick.timestamp for tick in path])

    def test_filter_builder_uses_same_feature_contract(self) -> None:
        from tests.event_helpers import (
            build_context,
            make_candles,
            make_event,
            make_window,
        )
        from engines.data.feature_builder import MarketSnapshotBuilder

        candles = make_candles(30, ticks_per_candle=20)
        window = make_window(
            candles,
            forming_prices=[1.10010, 1.10012, 1.10015, 1.10016, 1.10018],
        )
        context = build_context(candles)
        snapshot = MarketSnapshotBuilder().build(window, context=context)
        event = make_event(
            price=float(window.current_price),
            timestamp=float(window.event_timestamp),
        )
        result = FilterFeatureBuilder().build(
            snapshot,
            event.features,
            event_id=event.event_id,
            event_direction=event.event_direction,
            trigger_level=event.trigger_level,
            reading="rotation",
            side=-1,
        )
        self.assertEqual(FILTER_FEATURE_SCHEMA_VERSION, result.schema_version)
        self.assertEqual("4.0.0", result.schema_version)
        self.assertEqual(set(FILTER_FEATURES), set(result.features))
        self.assertIn("path_approach_3_atr3", result.features)
        self.assertEqual(1.0, result.features["side_put"])


if __name__ == "__main__":
    unittest.main()
