"""Cycle-driven engine tests: calibration, streak, cycle, trigger, runtime.

Ported from the donor's unit tests at absorption and extended with the
bars-only entry and the eight-candle warmup contract.
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from engines.contracts import TickData
from engines.data.candles import CandleSnapshot, PriceTick
from engines.signal.cycle_driven.bar_trigger import measure_bar_trigger
from engines.signal.cycle_driven.c8_trigger import (
    TriggerConfig,
    evaluate_trigger,
    measure_all_triggers,
    pick_trigger,
)
from engines.signal.cycle_driven.calibration import CycleDrivenCalibration
from engines.signal.cycle_driven.cycle import measure_cycle
from engines.signal.cycle_driven.streak import Streak, StreakConfig, detect_streak
from engines.signal.cycle_driven.trigger import TriggerEngine


def make_candle(
    start: float,
    open_: float,
    close: float,
    high: float | None = None,
    low: float | None = None,
    *,
    ticks: bool = True,
) -> CandleSnapshot:
    high = high if high is not None else max(open_, close) + 0.2
    low = low if low is not None else min(open_, close) - 0.2
    if ticks:
        distribution = (
            PriceTick(timestamp=start, price=open_, sequence=0),
            PriceTick(timestamp=start + 30.0, price=close, sequence=1),
        )
        tick_count = 2
    else:
        distribution = ()
        tick_count = 0
    return CandleSnapshot(
        start_timestamp=start,
        open=open_,
        high=high,
        low=low,
        close=close,
        tick_count=tick_count,
        ticks=distribution,
        source="broker_seed",
    )


def series(closes: list[float]) -> list[CandleSnapshot]:
    candles = []
    for index, close in enumerate(closes):
        open_ = closes[index - 1] if index else close - 1.0
        candles.append(make_candle(index * 60.0, open_, close))
    return candles


def up_streak(length: int) -> list[CandleSnapshot]:
    candles = []
    price = 100.0
    for index in range(length):
        open_ = price
        close = open_ + 1.0
        candles.append(make_candle(index * 60.0, open_, close))
        price = close
    return candles


def make_streak(direction: int = 1) -> Streak:
    return Streak(
        length=5 * direction,
        direction=direction,
        start_index=2,
        body_mean=0.7,
        body_last=0.7,
        body_mean_atr=1.0,
        body_last_atr=1.0,
        body_slope=0.0,
        wick_growth=0.0,
        range_slope=0.0,
        close_position=0.8,
        streak_atr=1.0,
        efficiency=0.8,
        overlap_mean=0.5,
        last_high=101.0,
        last_low=99.0,
        start_timestamp=120.0,
        end_timestamp=360.0,
    )


def ticks(prices: list[float]) -> tuple[PriceTick, ...]:
    return tuple(
        PriceTick(timestamp=float(index), price=float(price), sequence=index)
        for index, price in enumerate(prices)
    )


class CalibrationTest(unittest.TestCase):
    def test_default_calibration_loads(self) -> None:
        calibration = CycleDrivenCalibration.load()
        self.assertEqual(calibration.mode, "rule")
        self.assertAlmostEqual(calibration.payout_floor, 0.86)
        self.assertEqual(calibration.streak.min_length, 3)
        self.assertEqual(calibration.cycle.window, 7)
        self.assertEqual(calibration.trigger.offset_seconds, 15)

    def test_invalid_mode_rejected(self) -> None:
        with self.assertRaises(ValueError):
            CycleDrivenCalibration.from_mapping({"mode": "nonsense"})

    def test_invalid_trigger_mode_rejected(self) -> None:
        with self.assertRaises(ValueError):
            CycleDrivenCalibration.from_mapping({"trigger_mode": "tick"})

    def test_trained_requires_model_path(self) -> None:
        with self.assertRaises(ValueError):
            CycleDrivenCalibration.from_mapping({"mode": "trained"})

    def test_mapping_round_trip(self) -> None:
        calibration = CycleDrivenCalibration.from_mapping(
            {"mode": "rule", "payout_floor": 0.9, "trigger_mode": "bar"}
        )
        self.assertAlmostEqual(calibration.payout_floor, 0.9)
        mapping = calibration.to_mapping()
        self.assertAlmostEqual(mapping["payout_floor"], 0.9)
        self.assertEqual(mapping["trigger_mode"], "bar")


class CycleTest(unittest.TestCase):
    def test_monotonic_up_cycle(self) -> None:
        cycle = measure_cycle(series([100, 101, 102, 103, 104, 105, 106]), 1.0)
        self.assertIsNotNone(cycle)
        assert cycle is not None
        self.assertEqual(cycle.shape, "monotonic_up")
        self.assertGreater(cycle.position, 0.8)
        self.assertGreater(cycle.net_atr, 0)
        self.assertGreater(cycle.efficiency, 0.5)

    def test_v_cycle(self) -> None:
        cycle = measure_cycle(series([100, 99, 98, 99, 100, 101, 102]), 1.0)
        assert cycle is not None
        self.assertEqual(cycle.shape, "v")

    def test_inverted_v_cycle(self) -> None:
        cycle = measure_cycle(series([98, 99, 100, 101, 100, 99, 98]), 1.0)
        assert cycle is not None
        self.assertEqual(cycle.shape, "inverted_v")

    def test_requires_seven_candles(self) -> None:
        self.assertIsNone(measure_cycle(series([100, 101, 102]), 1.0))


class StreakTest(unittest.TestCase):
    def test_detects_streak(self) -> None:
        streak = detect_streak(up_streak(5), 1.0)
        assert streak is not None
        self.assertEqual(streak.length, 5)
        self.assertEqual(streak.direction, 1)
        self.assertGreaterEqual(streak.run_position, 0.0)
        self.assertLessEqual(streak.run_position, 1.0)
        self.assertGreater(streak.body_mean, 0.5)

    def test_short_streak_returns_none(self) -> None:
        self.assertIsNone(detect_streak(up_streak(2), 1.0))

    def test_doji_breaks_streak(self) -> None:
        candles = up_streak(5)
        candles.append(make_candle(5 * 60.0, 105.0, 105.0, high=105.5, low=104.5))
        self.assertIsNone(detect_streak(candles, 1.0))

    def test_body_threshold(self) -> None:
        candles = up_streak(5)
        self.assertIsNone(
            detect_streak(candles, 1.0, StreakConfig(body_threshold=0.9))
        )


class TriggerTest(unittest.TestCase):
    def test_accept_when_c8_holds_above_extreme(self) -> None:
        trigger = evaluate_trigger(
            make_streak(1),
            open_timestamp=0.0,
            open_price=100.0,
            ticks=ticks([100.0, 102.0, 102.5]),
            event_timestamp=15.0,
            atr=1.0,
            config=TriggerConfig(offset_seconds=15),
        )
        self.assertTrue(trigger.evaluated)
        self.assertEqual(trigger.state, "accept")
        self.assertEqual(trigger.entry_price, 102.5)

    def test_reject_when_c8_returns_inside(self) -> None:
        trigger = evaluate_trigger(
            make_streak(1),
            open_timestamp=0.0,
            open_price=100.0,
            ticks=ticks([100.0, 102.0, 100.5]),
            event_timestamp=15.0,
            atr=1.0,
            config=TriggerConfig(offset_seconds=15),
        )
        self.assertEqual(trigger.state, "reject")
        self.assertTrue(trigger.t1_probe)
        self.assertTrue(trigger.t2_failed)

    def test_none_when_no_probe(self) -> None:
        trigger = evaluate_trigger(
            make_streak(1),
            open_timestamp=0.0,
            open_price=100.0,
            ticks=ticks([100.0, 100.5, 100.8]),
            event_timestamp=15.0,
            atr=1.0,
            config=TriggerConfig(offset_seconds=15),
        )
        self.assertEqual(trigger.state, "none")

    def test_not_evaluated_before_offset(self) -> None:
        trigger = evaluate_trigger(
            make_streak(1),
            open_timestamp=0.0,
            open_price=100.0,
            ticks=ticks([100.0, 102.0]),
            event_timestamp=10.0,
            atr=1.0,
            config=TriggerConfig(offset_seconds=15),
        )
        self.assertFalse(trigger.evaluated)

    def test_measure_all_triggers_body_expansion(self) -> None:
        measurements = measure_all_triggers(
            make_streak(1),
            open_timestamp=0.0,
            open_price=100.0,
            ticks=ticks([100.0, 100.6, 101.2, 101.8]),
            event_timestamp=3.0,
            atr=1.0,
            config=TriggerConfig(
                min_elapsed_seconds=0.0,
                body_multiple=0.5,
                velocity_min=10.0,
                acceleration_min=10.0,
                level_atr=10.0,
                reject_velocity_min=10.0,
            ),
        )
        self.assertIn("t3", measurements)
        picked = pick_trigger(measurements)
        assert picked is not None
        self.assertEqual(picked.trigger_kind, "t3")
        self.assertEqual(picked.state, "accept")

    def test_bar_trigger_follows_an_early_cycle(self) -> None:
        # A prior peak leaves price in the lower half of the cycle range while
        # the last candles run up; the phase rule follows the streak.
        cycle = measure_cycle(series([100, 120, 90, 90, 91, 92, 93]), 1.0)
        assert cycle is not None
        self.assertLessEqual(cycle.position, 0.5)
        trigger = measure_bar_trigger(
            make_streak(1),
            cycle,
            open_timestamp=480.0,
            open_price=93.0,
        )
        self.assertTrue(trigger.evaluated)
        self.assertEqual(trigger.trigger_kind, "bar")
        self.assertEqual(trigger.state, "accept")
        self.assertEqual(trigger.direction, 1)
        self.assertEqual(trigger.entry_price, 93.0)

    def test_bar_trigger_fades_a_late_cycle(self) -> None:
        cycle = measure_cycle(series([100, 101, 102, 103, 104, 105, 106]), 1.0)
        assert cycle is not None
        # Price closes near the cycle high, so a late cycle fades the streak.
        trigger = measure_bar_trigger(
            make_streak(1),
            cycle,
            open_timestamp=480.0,
            open_price=106.0,
        )
        self.assertEqual(trigger.state, "reject")
        self.assertEqual(trigger.direction, -1)


def build_snapshot(*, trigger_mode: str = "c8"):
    candles = [
        make_candle(0.0, 100.0, 100.2, high=100.5, low=99.8),
        make_candle(60.0, 100.2, 100.5, high=115.0, low=99.8),
        make_candle(120.0, 100.5, 100.0, high=101.0, low=99.8),
        make_candle(180.0, 101.0, 102.0),
        make_candle(240.0, 102.0, 103.0),
        make_candle(300.0, 103.0, 104.0),
        make_candle(360.0, 104.0, 105.0),
        make_candle(420.0, 105.0, 106.0),
    ]
    forming_ticks = (
        PriceTick(timestamp=480.0, price=106.0, sequence=0),
        PriceTick(timestamp=485.0, price=106.6, sequence=1),
        PriceTick(timestamp=486.0, price=107.2, sequence=2),
        PriceTick(timestamp=487.0, price=107.8, sequence=3),
    )
    source = SimpleNamespace(
        completed_candles=tuple(candles),
        forming_open_timestamp=480.0,
        forming_open_price=106.0,
        forming_ticks=forming_ticks,
        event_timestamp=487.0,
        current_price=107.8,
        min_tick_size=0.01,
    )
    context = SimpleNamespace(
        atr_7=1.0,
        levels={
            "high_7": 115.0,
            "low_7": 99.8,
            "vah_7": 110.0,
            "val_7": 100.0,
            "vah_3": 105.5,
            "val_3": 104.0,
            "poc_3": 105.0,
        },
    )
    return SimpleNamespace(
        source=source,
        candle_context=context,
        readiness=SimpleNamespace(snapshot_ready=True, warmup_reason=None),
    )


def build_state(payout: float, rows: list, *, trigger_mode: str = "c8"):
    return SimpleNamespace(
        asset="BTCUSD_otc",
        data_feature_snapshot=build_snapshot(trigger_mode=trigger_mode),
        current_tick=TickData(
            current_price=107.8,
            timestamp_ms=487_000,
            asset="BTCUSD_otc",
        ),
        candidate_sink=lambda **row: rows.append(row),
        payout_rate=payout,
    )


class EngineTest(unittest.TestCase):
    def test_engine_admits_and_ledgers(self) -> None:
        calibration = CycleDrivenCalibration.load()
        engine = TriggerEngine(settings=None, calibration=calibration)
        rows: list = []
        state = build_state(0.92, rows)
        signal = engine.generate_signal(tick=state.current_tick, state=state)
        self.assertIsNotNone(signal)
        assert signal is not None
        self.assertEqual(signal.direction, "CALL")
        self.assertEqual(signal.trade_type, "continuation")
        self.assertTrue(rows and rows[-1]["admitted"] is True)
        self.assertEqual(rows[-1]["reason"], "admitted")

    def test_engine_blocks_below_payout_floor(self) -> None:
        calibration = CycleDrivenCalibration.load()
        engine = TriggerEngine(settings=None, calibration=calibration)
        rows: list = []
        state = build_state(0.64, rows)
        signal = engine.generate_signal(tick=state.current_tick, state=state)
        self.assertIsNone(signal)
        self.assertTrue(rows and rows[-1]["admitted"] is False)
        self.assertEqual(rows[-1]["reason"], "payout_below_floor")

    def test_engine_abstains_below_probability_gate(self) -> None:
        calibration = CycleDrivenCalibration.from_mapping(
            {"mode": "rule", "rule_probability": 0.50}
        )
        engine = TriggerEngine(settings=None, calibration=calibration)
        rows: list = []
        state = build_state(0.92, rows)
        signal = engine.generate_signal(tick=state.current_tick, state=state)
        self.assertIsNone(signal)
        self.assertTrue(rows and rows[-1]["admitted"] is False)
        self.assertEqual(rows[-1]["reason"], "below_probability_gate")

    def test_bar_mode_evaluates_one_entry_per_candle(self) -> None:
        calibration = CycleDrivenCalibration.from_mapping(
            {"mode": "rule", "trigger_mode": "bar", "payout_floor": 0.86}
        )
        engine = TriggerEngine(settings=None, calibration=calibration)
        rows: list = []
        state = build_state(0.92, rows)
        first = engine.generate_signal(tick=state.current_tick, state=state)
        self.assertIsNotNone(first)
        second = engine.generate_signal(tick=state.current_tick, state=state)
        self.assertIsNone(second)
        self.assertEqual(engine.last_rejection["gate"], "bar_evaluated")


if __name__ == "__main__":
    unittest.main()
