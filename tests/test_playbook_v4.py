"""V4 price-only playbook/scorecard tests."""

from __future__ import annotations

import csv
import json
import math
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from engines.market.schedule import TradingSchedule
from engines.signal.event_driven.playbook_v4 import (
    BlitzPolicy,
    PRICE_FEATURE_SCHEMA_VERSION,
    PriceSeries,
    build_playbook_v4,
    compute_price_features,
    evaluate_v4_candidate,
    explain_bundle_candidate,
    family_specs_for_asset,
    load_bundle,
    resolve_tick_trade,
    score_v4_features,
    simulate_bundle_from_settings,
    simulate_family_trades,
    verify_bundle,
)

ROOT = Path(__file__).resolve().parents[1]


def _ts(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: float = 0.0) -> float:
    return datetime(year, month, day, hour, minute, int(second), tzinfo=timezone.utc).timestamp() + (second - int(second))


def _write_history(root: Path, bars):
    asset_dir = root / "history" / "assets" / "AXY"
    asset_dir.mkdir(parents=True, exist_ok=True)
    with (asset_dir / "candles-5s.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["start", "end", "open", "high", "low", "close", "volume", "size", "candle_id", "asset", "provenance"])
        for index, (stamp, open_, high, low, close) in enumerate(bars):
            writer.writerow([stamp, stamp + 5, open_, high, low, close, 1.0, 5, index + 1, "AXY", "broker_seed"])
    with (asset_dir / "synthetic-5s-ticks.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["received_at_ms", "price", "bid", "ask", "sequence", "provenance"])
        seq = 0
        for stamp, open_, high, low, close in bars:
            for offset, price in ((0.5, open_), (2.5, (open_ + close) / 2.0), (4.5, close)):
                seq += 1
                ms = int(round((stamp + offset) * 1000))
                writer.writerow([ms, price, price, price, seq, "synthetic_5s"])


def _write_live(root: Path, bars):
    asset_dir = root / "ticks" / "AXY"
    asset_dir.mkdir(parents=True, exist_ok=True)
    path = asset_dir / "2026-12-18.csv"
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["received_at_ms", "price", "bid", "ask", "sequence", "provenance"])
        seq = 0
        for stamp, open_, high, low, close in bars:
            for offset, price in ((0.5, open_), (2.5, (open_ + close) / 2.0), (4.5, close)):
                seq += 1
                writer.writerow(
                    [int(round((stamp + offset) * 1000)), price, price, price, seq, "live"]
                )


def _wave_bars(start: float, count: int):
    bars = []
    previous = 100.0
    for index in range(count):
        close = 100.0 + 0.75 * math.sin(index / 16.0) + 0.0004 * index
        open_ = previous
        high = max(open_, close) + 0.01
        low = min(open_, close) - 0.01
        bars.append((start + index * 5.0, open_, high, low, close))
        previous = close
    return bars


def _fixture_data(root: Path):
    synthetic_bars = []
    for day in (14, 15, 16):
        synthetic_bars.extend(_wave_bars(_ts(2026, 12, day, 0, 0), 720))
    live_bars = _wave_bars(_ts(2026, 12, 18, 0, 0), 720)
    _write_history(root, synthetic_bars)
    _write_live(root, live_bars)
    settings = {
        "lanes": [
            {
                "symbol": "AXY",
                "active_id": 2335,
                "display_name": "Australian Dollar Index",
                "collect_only": True,
                "min_tick_size": 1e-5,
                "pip_size": 0.001,
            }
        ]
    }
    settings_path = root / "settings.json"
    settings_path.write_text(json.dumps(settings), encoding="utf-8")
    return settings_path


class V4PriceFeatureTest(unittest.TestCase):
    def test_returns_require_contiguous_bars_and_are_causal(self) -> None:
        ts = [100.0 + 5.0 * i for i in range(40)]
        close = [100.0 + i for i in range(40)]
        features = compute_price_features(
            ts, close, [value + 0.5 for value in close], [value - 0.5 for value in close], close
        )
        # ret_24 at index 24 uses index 0 exactly at +120s.
        self.assertAlmostEqual(features["ret_24"][24], close[24] / close[0] - 1.0, places=12)
        self.assertTrue(math.isnan(features["ret_24"][23]))
        # Changing a future bar does not alter earlier features.
        fixed_before = features["ret_24"][30]
        close2 = list(close)
        close2[35] = 999.0
        features2 = compute_price_features(
            ts, close2, [value + 0.5 for value in close2], [value - 0.5 for value in close2], close2
        )
        self.assertEqual(fixed_before, features2["ret_24"][30])
        self.assertNotEqual(features["ret_24"][35], features2["ret_24"][35])
        # Gap breaks contiguity and returns NaN.
        ts_gap = ts[:30] + [value + 1000.0 for value in ts[30:]]
        features_gap = compute_price_features(
            ts_gap, close, [value + 0.5 for value in close], [value - 0.5 for value in close], close
        )
        self.assertTrue(math.isnan(features_gap["ret_24"][30]))

    def test_blitz_tick_resolution_latency_draw_and_direction(self) -> None:
        times = [100.0 + 0.5, 160.0 + 0.5]
        prices = [100.0, 99.0]
        put = resolve_tick_trade(times, prices, 100.0, -1, 0.85)
        self.assertIsNotNone(put)
        self.assertEqual(put["outcome"], "win")
        self.assertAlmostEqual(put["net_return"], 0.85)
        call = resolve_tick_trade(times, prices, 100.0, 1, 0.85)
        self.assertEqual(call["outcome"], "loss")
        self.assertAlmostEqual(call["net_return"], -1.0)
        draw = resolve_tick_trade([100.3, 160.3], [100.0, 100.0], 100.0, -1, 0.85)
        self.assertEqual(draw["outcome"], "draw")
        self.assertEqual(draw["net_return"], 0.0)
        missing = resolve_tick_trade([100.3], [100.0], 100.0, -1, 0.85)
        self.assertIsNone(missing)
        # Latency of 0.3 moves the first eligible entry tick.
        shifted = resolve_tick_trade([100.1, 100.4, 160.4], [90.0, 100.0, 101.0], 100.0, 1, 0.85)
        self.assertEqual(shifted["entry_price"], 100.0)
        self.assertEqual(shifted["outcome"], "win")


class V4SimulationAndScoringTest(unittest.TestCase):
    def _series(self, count: int = 240):
        ts = [1000.0 + 5.0 * i for i in range(count)]
        close = [100.0 + 0.5 * math.sin(i / 8.0) + 0.01 * i for i in range(count)]
        high = [value + 0.1 for value in close]
        low = [value - 0.1 for value in close]
        features = compute_price_features(ts, close, high, low, close)
        return PriceSeries(
            asset="AXY",
            provenance="synthetic_5s",
            ts=np.asarray(ts, dtype=float),
            open=np.asarray(ts, dtype=float),
            high=np.asarray(high, dtype=float),
            low=np.asarray(low, dtype=float),
            close=np.asarray(close, dtype=float),
            volume=np.ones(len(ts), dtype=float),
            session_day=np.array(["2026-12-14"] * len(ts), dtype=object),
            features=features,
        )

    def test_quiet_cooldown_schedule_and_out_of_trade_reasons(self) -> None:
        series = self._series()
        # Force a known feature directly to test timing/state mechanics.
        series.features["ret_24"] = [1.0, 1.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 1.0] + [0.0] * (len(series) - 15)
        family = {
            "family_id": "test-family",
            "asset": "AXY",
            "side": "PUT",
            "status": "watch",
            "setup": {
                "feature": "ret_24",
                "operator": ">=",
                "threshold": 0.5,
                "quiet_seconds": 300.0,
                "cooldown_seconds": 300.0,
            },
        }
        # Sorted ticks every 5s: PUT wins because price marks down at tick index 12.
        tick_steps = len(series) + 30
        tick_times = [1000.5 + 5.0 * i for i in range(tick_steps)]
        tick_prices = [99.0 if i >= 12 else 100.0 for i in range(tick_steps)]

        result = simulate_family_trades(
            series,
            np.asarray(tick_times, dtype=float),
            np.asarray(tick_prices, dtype=float),
            family,
            payout_rate=0.85,
            policy=BlitzPolicy(latency_seconds=0.3, max_tick_gap_seconds=2.0),
            include_features=True,
        )
        # Signals at bars 0,6,12 (bar 2 blocked by 300s quiet; bar 8 and 14 blocked).
        self.assertGreaterEqual(result["counters"]["extreme_bars"], 5)
        self.assertGreater(len(result["trades"]), 0)
        self.assertGreater(result["counters"]["quiet_blocked"], 0)
        # Schedule closed blocks entries.
        always_closed = TradingSchedule.from_mapping(
            {
                "timezone_offset_hours": 0,
                "entry_buffer_seconds": 0,
                "weekly": {day: [] for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")},
            }
        )
        blocked = simulate_family_trades(
            series,
            np.asarray(tick_times, dtype=float),
            np.asarray(tick_prices, dtype=float),
            family,
            schedule=always_closed,
            payout_rate=0.85,
            include_features=False,
        )
        self.assertEqual(blocked["trades"], [])
        self.assertGreater(blocked["counters"]["schedule_blocked"], 0)

        scorecard = {
            "axes": [
                {
                    "axis": "overextension",
                    "feature": "ret_24",
                    "max_points": 1,
                    "cuts": [{"minimum": 0.5, "points": 1}],
                }
            ],
            "calibration": {"probability_by_total": {"0": 0.40, "1": 0.70}},
        }
        bundle = {
            "playbook": {"families": [family], "bundle_id": "test"},
            "scorecard": scorecard,
            "bands": {
                "bands": [
                    {"id": "ev_negative", "min_expected_value": -1.0, "admission": "deny", "cap": 1.0},
                    {"id": "ev_positive_low", "min_expected_value": 0.0, "admission": "allow", "cap": 1.0},
                ]
            },
            "manifest": {
                "bundle_id": "test",
                "schema_version": "4.0.0",
                "evidence_status": "insufficient_validation",
                "production_ready": False,
            },
        }
        self.assertEqual(score_v4_features(scorecard, {"ret_24": 0.8})["score"], 1)
        self.assertAlmostEqual(score_v4_features(scorecard, {"ret_24": 0.8})["probability"], 0.70)
        feature = {"ret_24": 0.8}
        state = {
            "signal_timestamp": 1005.0,
            "last_extreme_timestamp": None,
            "last_entry_timestamp": None,
            "entry_allowed": True,
        }
        allowed = evaluate_v4_candidate(bundle, "test-family", feature, 0.85, state=state)
        self.assertEqual(allowed["admission"], "allow")
        denied_setup = evaluate_v4_candidate(
            bundle, "test-family", {"ret_24": 0.1}, 0.85, state=state
        )
        self.assertEqual(denied_setup["admission"], "deny")
        self.assertIn("setup_not_met", denied_setup["reasons"])
        denied_quiet = evaluate_v4_candidate(
            bundle,
            "test-family",
            feature,
            0.85,
            state=dict(state, last_extreme_timestamp=900.0),
        )
        self.assertIn("not_fresh_extreme", denied_quiet["reasons"])
        denied_schedule = evaluate_v4_candidate(
            bundle,
            "test-family",
            feature,
            0.85,
            state=dict(state, entry_allowed=False),
        )
        self.assertIn("schedule_closed_or_preclose", denied_schedule["reasons"])
        denied_prod = evaluate_v4_candidate(
            bundle,
            "test-family",
            feature,
            0.85,
            state=state,
            require_production_evidence=True,
        )
        self.assertEqual(denied_prod["admission"], "deny")
        self.assertIn("bundle_not_production_ready", denied_prod["reasons"])
        denied_band = evaluate_v4_candidate(
            bundle, "test-family", feature, 0.30, state=state
        )
        self.assertEqual(denied_band["admission"], "deny")
        self.assertTrue(any(reason.startswith("ev_band_deny") for reason in denied_band["reasons"]))


class V4BuildRoundTripTest(unittest.TestCase):
    def test_build_verify_explain_and_simulate_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings_path = _fixture_data(root)
            bundle_dir = root / "bundle"
            report_dir = root / "report"
            result = build_playbook_v4(
                bundle_dir=bundle_dir,
                report_dir=report_dir,
                settings_path=settings_path,
                tick_root=root / "ticks",
                history_root=root / "history" / "assets",
                asset="AXY",
                payout_rate=0.85,
                bootstrap_reps=100,
            )
            self.assertFalse(result["production_ready"])
            self.assertIn(
                result["evidence_status"],
                ("discovery_only", "insufficient_validation", "validation_failed"),
            )
            verification = verify_bundle(bundle_dir)
            self.assertTrue(verification["ok"], verification["issues"])
            bundle = load_bundle(bundle_dir)
            self.assertEqual(
                bundle["playbook"]["feature_schema_version"], PRICE_FEATURE_SCHEMA_VERSION
            )
            example = bundle["examples"]["worked_example"]
            explained = explain_bundle_candidate(bundle, example)
            self.assertEqual(
                explained["evaluation"]["admission"],
                example["evaluation"]["admission"],
            )
            denied = explain_bundle_candidate(
                bundle, example, require_production_evidence=True
            )
            self.assertEqual(denied["evaluation"]["admission"], "deny")
            self.assertIn("bundle_not_production_ready", denied["evaluation"]["reasons"])
            # Tampering breaks verification.
            scorecard_path = bundle_dir / "scorecard.json"
            scorecard_path.write_text(
                scorecard_path.read_text(encoding="utf-8") + "\n", encoding="utf-8"
            )
            self.assertFalse(verify_bundle(bundle_dir)["ok"])
            # Restore and simulate from settings.
            build_playbook_v4(
                bundle_dir=bundle_dir,
                report_dir=report_dir,
                settings_path=settings_path,
                tick_root=root / "ticks",
                history_root=root / "history" / "assets",
                asset="AXY",
                payout_rate=0.85,
                bootstrap_reps=100,
            )
            sim = simulate_bundle_from_settings(
                bundle_dir=bundle_dir,
                report_dir=report_dir,
                settings_path=settings_path,
                tick_root=root / "ticks",
                history_root=root / "history" / "assets",
                bootstrap_reps=100,
            )
            self.assertIn(sim["evidence_status"], ("discovery_only", "insufficient_validation", "validation_failed"))
            self.assertTrue((report_dir / "v4_playbook_scorecard_report.json").is_file())
            self.assertTrue((report_dir / "v4_playbook_scorecard_report.md").is_file())


class V4FrozenBundleTest(unittest.TestCase):
    def test_frozen_v4_bundle_verifies_and_fails_closed(self) -> None:
        bundle_dir = ROOT / "config" / "playbooks" / "v4"
        verification = verify_bundle(bundle_dir)
        self.assertTrue(verification["ok"], verification["issues"])
        bundle = load_bundle(bundle_dir)
        manifest = bundle["manifest"]
        self.assertEqual(manifest["bundle_id"], "iq-price-playbook-v4")
        self.assertEqual(manifest["asset"], "MULTI_ASSET")
        self.assertFalse(manifest["production_ready"])
        self.assertIn(manifest["evidence_status"], ("insufficient_validation", "validation_failed"))
        settings = json.loads((ROOT / "settings.json").read_text(encoding="utf-8"))
        catalog_symbols = [lane["symbol"] for lane in settings["lanes"]]
        self.assertEqual(list(manifest["assets"]), catalog_symbols)
        self.assertEqual(set(manifest["asset_layers"]), set(catalog_symbols))
        family_ids = [family["family_id"] for family in bundle["playbook"]["families"]]
        self.assertEqual(len(family_ids), len(set(family_ids)))
        self.assertEqual(set(family_ids), set(bundle["scorecard"]["families"]))
        for symbol in catalog_symbols:
            layer = manifest["asset_layers"][symbol]
            self.assertTrue(layer["watch_family_ids"], symbol)
            families = [
                family
                for family in bundle["playbook"]["families"]
                if family.get("asset") == symbol
            ]
            self.assertTrue(families, symbol)
            self.assertTrue(
                any(family.get("status") in ("watch", "production") for family in families),
                symbol,
            )
            self.assertIn(symbol, manifest["asset_layers"])
        # Supplemental families cover the assets with zero base watch families.
        for symbol in (
            "SOLUSD_OTC",
            "TRON_OTC",
            "HK33_N",
            "COFFEE_OTC",
            "EU50_N",
            "GER30_N",
            "BTCUSD_op",
        ):
            self.assertGreater(len(manifest["asset_layers"][symbol]["family_ids"]), 6)
        example = bundle["examples"]["worked_example"]
        self.assertIn(example["asset"], catalog_symbols)
        allowed = explain_bundle_candidate(bundle, example)
        self.assertIsInstance(allowed["evaluation"], dict)
        denied = explain_bundle_candidate(bundle, example, require_production_evidence=True)
        self.assertEqual(denied["evaluation"]["admission"], "deny")
        self.assertIn("bundle_not_production_ready", denied["evaluation"]["reasons"])
        self.assertFalse((bundle["playbook"].get("scope") or {}).get("runtime_activation") == "enabled")


class V4FamilySpecTest(unittest.TestCase):
    def test_family_specs_cover_catalog_assets(self) -> None:
        settings = json.loads((ROOT / "settings.json").read_text(encoding="utf-8"))
        global_ids: set[str] = set()
        for lane in settings["lanes"]:
            symbol = lane["symbol"]
            specs = family_specs_for_asset(symbol)
            ids = [str(spec["family_id"]) for spec in specs]
            self.assertEqual(len(ids), len(set(ids)), symbol)
            self.assertGreaterEqual(len(specs), 6, symbol)
            for family_id in ids:
                self.assertNotIn(family_id, global_ids)
                global_ids.add(family_id)
            for spec in specs:
                self.assertEqual(spec.get("asset"), symbol)
        axy_ids = [spec["family_id"] for spec in family_specs_for_asset("AXY")]
        self.assertEqual(
            axy_ids,
            [
                "v4-axy-fresh-overbought-fade",
                "v4-axy-fast-overbought-fade",
                "v4-axy-ema-overbought-fade",
                "v4-axy-rsi-overbought-fade",
                "v4-axy-ema-oversold-bounce",
                "v4-axy-rsi-oversold-bounce",
            ],
        )
        self.assertGreater(len(family_specs_for_asset("TRON_OTC")), 6)


if __name__ == "__main__":
    unittest.main()
