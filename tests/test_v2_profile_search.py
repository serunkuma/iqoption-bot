"""Tests for neutral v2 profile calibration, search, simulation, and validation."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from engines.market.schedule import TradingSchedule
from engines.risk.condition import (
    ConditionRiskController,
    cautious_policy_failures,
)
from engines.signal.event_driven.manual_decision import (
    evaluate_candidate,
    select_candidate_playbook,
)
from engines.signal.event_driven.playbook_matcher import (
    PlaybookMatcher,
    load_bundle,
    load_matcher_policy,
)
from tools.manual import validation as validation_mod
from tools.manual import v2_profiles as v2_profiles_mod
from tools.manual.v2_profiles import (
    BREAKEVEN,
    ASSETS,
    SPLIT_DATES,
    active_hour_breakdown,
    active_hours,
    bands_from_floor,
    calibration_audit,
    fit_calibration,
    lane_schedule,
    load_search_policy,
    prepare_v2_rows,
    search_policy_path,
    simulate_v2,
    validate_profile_band_table,
)
from tests.test_playbook_matcher import _flat_row

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "v2_manual_profile.json"


def _fixture_payload():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _synthetic_rows(count_per_day: int = 60, *, split: str = "discovery"):
    days = (
        ["2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10"]
        if split == "discovery"
        else ["2026-12-11"]
        if split == "holdout"
        else ["2026-12-14"]
    )
    rows = []
    for day_index, day in enumerate(days):
        for index in range(count_per_day):
            row = _flat_row()
            row.update(
                {
                    "asset": "XAUUSD_op",
                    "timestamp": 1796600000.0
                    + day_index * 86400.0
                    + (index % 12) * 3600.0
                    + index * 0.01,
                    "day": day,
                    "split": split,
                    "outcome": "win" if (index + day_index) % 2 == 0 else "loss",
                    "event_id": 4,
                    "reading": "rotation",
                    "direction": "PUT",
                    "trigger_level": "high_3",
                }
            )
            rows.append(row)
    return rows


class CalibrationFitTest(unittest.TestCase):
    def _prepared_calibration_rows(self):
        rows = []
        days = ["2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10"]
        for day_index, day in enumerate(days):
            for index in range(120):
                rows.append(
                    {
                        "_v2_day": day,
                        "_v2_playbook_id": "pb-test" if index < 60 else "pb-other",
                        "_v2_total_score": index % 16,
                        "_v2_total_max": 15,
                        "_v2_outcome_code": 1 if (index + day_index) % 2 == 0 else 0,
                        "timestamp": 1796600000.0 + day_index * 86400.0 + index,
                        "asset": "XAUUSD_op",
                        "outcome": "win" if (index + day_index) % 2 == 0 else "loss",
                    }
                )
        return rows

    def test_day_blocked_fit_is_monotone_and_records_offsets(self) -> None:
        rows = self._prepared_calibration_rows()
        calibration, enriched = fit_calibration(
            rows,
            asset="XAUUSD_op",
            playbook_ids=["pb-test", "pb-other"],
            total_max=15,
            offsets_mode="zero_baseline",
        )
        table = calibration["probabilities_by_total"]
        values = [table[str(score)] for score in range(16)]
        self.assertEqual(sorted(values), values)
        self.assertEqual(16, len(table))
        self.assertIn("pb-test", calibration["family_offsets"])
        self.assertIn("pb-other", calibration["family_offsets"])
        for offset in calibration["family_offsets"].values():
            self.assertGreaterEqual(offset, -3)
            self.assertLessEqual(offset, 3)
            self.assertEqual(0, offset)
        self.assertEqual(
            "zero_baseline",
            calibration["derivation"]["offsets_mode"],
        )
        self.assertTrue(all("_v2_oof_probability" in row for row in enriched))
        self.assertEqual(480, calibration["day_blocked_oof"]["n"])
        self.assertEqual(4, len(calibration["day_blocked_oof"]["days"]))
        self.assertTrue(calibration["calibration_sha256"])

    def test_stable_family_offsets_require_cross_fold_consistency(self) -> None:
        rows = []
        days = ["2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10"]
        for day_index, day in enumerate(days):
            for score in range(11):
                wins = round(200 * (score + 1) / 11)
                for index in range(200):
                    rows.append(
                        {
                            "_v2_day": day,
                            "_v2_playbook_id": "pb-other",
                            "_v2_total_score": score,
                            "_v2_total_max": 15,
                            "_v2_outcome_code": 1 if index < wins else 0,
                        }
                    )
            for index in range(80):
                rows.append(
                    {
                        "_v2_day": day,
                        "_v2_playbook_id": "pb-hot",
                        "_v2_total_score": 2,
                        "_v2_total_max": 15,
                        "_v2_outcome_code": 1 if index < 76 else 0,
                    }
                )
        calibration, _ = fit_calibration(
            rows,
            asset="XAUUSD_op",
            playbook_ids=["pb-hot", "pb-other"],
            total_max=15,
            offsets_mode="stable",
        )
        self.assertEqual("stable", calibration["support"]["family_offset_mode"])
        self.assertTrue(calibration["support"]["family_offset_stable"])
        self.assertEqual(3, calibration["family_offsets"]["pb-hot"])
        self.assertEqual(0, calibration["family_offsets"]["pb-other"])
        self.assertTrue(
            calibration["support"]["families"]["pb-hot"]["stable"]
        )

    def test_stable_offset_is_zero_when_folds_disagree(self) -> None:
        rows = []
        days = ["2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10"]
        for day_index, day in enumerate(days):
            for score in range(11):
                wins = round(200 * (score + 1) / 11)
                for index in range(200):
                    rows.append(
                        {
                            "_v2_day": day,
                            "_v2_playbook_id": "pb-other",
                            "_v2_total_score": score,
                            "_v2_total_max": 15,
                            "_v2_outcome_code": 1 if index < wins else 0,
                        }
                    )
            hot_wins = 76 if day_index < 2 else 0
            for index in range(80):
                rows.append(
                    {
                        "_v2_day": day,
                        "_v2_playbook_id": "pb-hot",
                        "_v2_total_score": 2,
                        "_v2_total_max": 15,
                        "_v2_outcome_code": 1 if index < hot_wins else 0,
                    }
                )
        calibration, _ = fit_calibration(
            rows,
            asset="XAUUSD_op",
            playbook_ids=["pb-hot", "pb-other"],
            total_max=15,
            offsets_mode="stable",
        )
        self.assertEqual(0, calibration["family_offsets"]["pb-hot"])
        self.assertFalse(calibration["support"]["families"]["pb-hot"]["stable"])

    def _audit_calibration(self, table_max=0.60, offsets=None):
        values = [0.48] * 15 + [float(table_max)]
        return {
            "probabilities_by_total": {
                str(index): value for index, value in enumerate(values)
            },
            "family_offsets": {"pb-test": 0} if offsets is None else offsets,
            "support": {"family_offset_stable": True},
        }

    def _audit_rows(self, days=("d1", "d2"), probability=0.56, wins=True):
        rows = []
        for day in days:
            for index in range(30):
                rows.append(
                    {
                        "_v2_day": day,
                        "_v2_outcome_code": 1 if wins else 0,
                        "_v2_oof_probability": probability,
                    }
                )
        return rows

    def test_audit_requires_final_table_and_realized_high_tail(self) -> None:
        audit = calibration_audit(
            self._audit_calibration(table_max=0.50),
            self._audit_rows(),
        )
        self.assertFalse(audit["final_table_clears_breakeven"])
        self.assertFalse(audit["ready_for_search"])
        self.assertTrue(
            any("final calibration table max" in item for item in audit["failures"])
        )
        losing = calibration_audit(
            self._audit_calibration(table_max=0.60),
            self._audit_rows(probability=0.56, wins=False),
        )
        self.assertTrue(losing["final_table_clears_breakeven"])
        self.assertFalse(losing["oof_high_tail_realized_clears_breakeven"])
        self.assertFalse(losing["ready_for_search"])
        self.assertTrue(
            any("realized win rate" in item for item in losing["failures"])
        )

    def test_audit_requires_high_tail_support_across_days(self) -> None:
        single_day = calibration_audit(
            self._audit_calibration(table_max=0.60),
            self._audit_rows(days=("d1",), probability=0.56, wins=True),
        )
        self.assertEqual(1, single_day["oof_high_tail_support_days"])
        self.assertFalse(single_day["oof_high_tail_supported"])
        self.assertFalse(single_day["ready_for_search"])
        ready = calibration_audit(
            self._audit_calibration(table_max=0.60),
            self._audit_rows(days=("d1", "d2"), probability=0.56, wins=True),
        )
        self.assertTrue(ready["final_table_clears_breakeven"])
        self.assertTrue(ready["oof_high_tail_realized_clears_breakeven"])
        self.assertTrue(ready["oof_high_tail_supported"])
        self.assertTrue(ready["ready_for_search"])
        self.assertEqual([], ready["failures"])

    def test_profile_bands_never_below_break_even(self) -> None:
        bands = bands_from_floor(BREAKEVEN)
        self.assertEqual(8, len(bands))
        self.assertGreaterEqual(bands[1]["min_probability"], BREAKEVEN - 1e-6)
        with self.assertRaises(ValueError):
            validate_profile_band_table(
                [
                    {**band, "min_probability": 0.50 if band["id"] == "edge_low_1" else band["min_probability"]}
                    for band in bands
                ]
            )


class SimulateV2Test(unittest.TestCase):
    def test_simulation_respects_open_trade_and_cooldown(self) -> None:
        payload = _fixture_payload()
        rows = []
        for index, stamp in enumerate((100.0, 110.0, 161.0, 200.0)):
            row = _flat_row()
            row.update(
                {
                    "asset": "XAUUSD_op",
                    "timestamp": stamp,
                    "day": "2026-12-11",
                    "outcome": "win" if index % 2 == 0 else "loss",
                    "event_id": 4,
                    "reading": "rotation",
                    "direction": "PUT",
                    "trigger_level": "high_3",
                    "_v2_playbook_id": "pb-e4-rotation-liquidity-sweep-reversal",
                    "_v2_total_score": 10,
                    "_v2_total_max": 15,
                }
            )
            rows.append(row)
        stats = simulate_v2(
            rows,
            calibration=payload["calibration"],
            bands=payload["probability_bands"],
            gate={"enabled": False},
            cooldown_seconds=60.0,
            condition_risk=payload["condition_risk"],
            allowed_families=payload["allowed_families"],
            payout=0.86,
            hours=1.0,
        )
        stamps = [trade["timestamp"] for trade in stats["trades_detail"]]
        self.assertEqual([100.0, 161.0], stamps)
        self.assertEqual(2, stats["decided"])
        self.assertEqual(2.0, stats["trades_per_hour"])


class SharedDecisionParityTest(unittest.TestCase):
    def _fixture_runtime_parts(self):
        payload = _fixture_payload()
        bundle = load_bundle("v2")
        policy = load_matcher_policy()
        matcher = PlaybookMatcher(
            bundle,
            policy,
            mode="shadow",
            profile_calibration=payload["calibration"],
            probability_bands=payload["probability_bands"],
        )
        playbook = next(
            pb
            for pb in bundle.playbook["playbooks"]
            if pb["id"] == "pb-e4-rotation-liquidity-sweep-reversal"
        )
        return payload, bundle, matcher, playbook

    def test_runtime_matcher_and_shared_search_scoring_band_parity(self) -> None:
        payload, bundle, matcher, playbook = self._fixture_runtime_parts()
        row = _flat_row()
        runtime = matcher.evaluate_row(row, payout=0.86)
        shared = evaluate_candidate(
            row,
            playbook,
            bundle.scorecard,
            payload["calibration"],
            payload["probability_bands"],
            payout=0.86,
        )
        runtime_score = runtime["scorecard"]
        self.assertEqual(runtime["playbook_id"], playbook["id"])
        self.assertEqual(runtime_score["total_score"], shared["total_score"])
        self.assertEqual(runtime_score["score_offset"], shared["score_offset"])
        self.assertEqual(runtime_score["effective_score"], shared["effective_score"])
        self.assertAlmostEqual(
            runtime["rubric_probability"], shared["probability"], places=6
        )
        self.assertEqual(runtime["sizing"]["probability_band"], shared["band_id"])
        self.assertEqual(runtime["sizing"]["admission"], shared["admission"])
        self.assertEqual(runtime["sizing"]["raw_band_cap"], shared["band_cap"])
        self.assertAlmostEqual(
            runtime["scorecard"]["expected_value"], shared["expected_value"], places=6
        )
        self.assertAlmostEqual(
            runtime["scorecard"]["edge"], shared["edge"], places=6
        )

    def test_prepare_playbook_selection_matches_runtime_matcher(self) -> None:
        payload, bundle, matcher, _playbook = self._fixture_runtime_parts()
        row = _flat_row()
        row.update(
            {
                "asset": "XAUUSD_op",
                "timestamp": 1796600000.0,
                "day": "2026-12-07",
                "split": "discovery",
                "outcome": "win",
            }
        )
        runtime = matcher.evaluate_row(row, payout=0.86)
        prepared = prepare_v2_rows(
            [row], bundle=bundle, policy=load_matcher_policy()
        )
        self.assertEqual(1, len(prepared))
        self.assertEqual(runtime["playbook_id"], prepared[0]["_v2_playbook_id"])
        self.assertEqual(
            runtime["scorecard"]["total_score"], prepared[0]["_v2_total_score"]
        )

    def test_cautious_condition_failures_are_shared(self) -> None:
        policy = {
            "schema_version": "1.0.0",
            "default": {"action": "allow"},
            "conditions": {
                "volatility.state=active": {
                    "action": "cautious",
                    "min_probability": 0.56,
                    "min_score": 0.7,
                }
            },
        }
        controller = ConditionRiskController(policy)
        result = controller.evaluate(
            {"volatility.state": "active", "auction_state.label": "balance"},
            probability=0.55,
            score=0.65,
        )
        shared = cautious_policy_failures(
            policy["conditions"]["volatility.state=active"],
            probability=0.55,
            score=0.65,
            expected_value=None,
        )
        self.assertEqual(result["failures"], shared)
        self.assertIn("condition_cautious", shared)


class PerAssetPolicyAndHoursTest(unittest.TestCase):
    def test_all_five_asset_policies_and_split_dates(self) -> None:
        import pandas as pd

        self.assertEqual(
            set(ASSETS),
            {"XAUUSD_op", "US2000_N", "USSPX500_N", "USOUSD_op", "DXY"},
        )
        for asset in ASSETS:
            path = search_policy_path(asset)
            self.assertTrue(path.is_file(), asset)
            policy = load_search_policy(asset)
            self.assertEqual(asset, policy["asset"])
            self.assertFalse(policy["settings_json_write"])
            self.assertTrue(policy["bands"]["fixed_canonical_ladder"])
            self.assertEqual(BREAKEVEN, policy["bands"]["edge_low_1_floor"])
            self.assertEqual(
                "synthetic_tick_file",
                policy["active_hour"]["coverage"]["discovery"]["source"],
            )
            self.assertEqual(
                "tick_store",
                policy["active_hour"]["coverage"]["live_validation"]["source"],
            )
            parquet = (
                ROOT / "data" / "playbooks" / "v1" / "discovery" / f"{asset}.parquet"
            )
            frame = pd.read_parquet(parquet, columns=["split", "day"])
            actual = {
                split: sorted({str(day) for day in group["day"]})
                for split, group in frame.groupby("split")
            }
            self.assertEqual(SPLIT_DATES[asset], actual, asset)

    def test_active_hours_require_schedule_open_and_tick_coverage(self) -> None:
        # Synthetic schedule: open only Monday 00:00-24:00 UTC.
        schedule = TradingSchedule.from_mapping(
            {
                "timezone_offset_hours": 0,
                "weekly": {"mon": [["00:00", "23:59"]]},
            }
        )
        # 2026-12-07 is a Monday; 2026-12-08 is a Tuesday (closed).
        rows = [
            {"received_at_ms": 1796601600_000, "price": 1.0},  # Mon 00:00
            {"received_at_ms": (1796605200_000), "price": 1.0},  # Mon 01:00
            {"received_at_ms": 1796688000_000, "price": 1.0},  # Tue 00:00 closed
        ]
        with tempfile.TemporaryDirectory() as tmp:
            tick_path = Path(tmp) / "ticks.csv"
            import pandas as pd

            pd.DataFrame(rows).to_csv(tick_path, index=False)
            policy = {
                "splits": {"discovery": ["2026-12-07", "2026-12-08"]},
                "active_hour": {
                    "coverage": {
                        "discovery": {
                            "source": "synthetic_tick_file",
                            "path": str(tick_path),
                        }
                    }
                },
            }
            v2_profiles_mod._COVERAGE_BREAKDOWN_CACHE.clear()
            with mock.patch.object(
                v2_profiles_mod, "lane_schedule", return_value=schedule
            ):
                breakdown = active_hour_breakdown(
                    "XAUUSD_op", "discovery", policy
                )
            self.assertEqual(3, breakdown["raw_hour_buckets"])
            self.assertEqual(1, breakdown["schedule_closed_hours_excluded"])
            self.assertEqual(2.0, breakdown["active_hours"])
            self.assertEqual(3, breakdown["tick_count"])
            self.assertEqual([], breakdown["files_missing"])
            self.assertIn("missing_dates", breakdown)

    def test_check_search_preflight_synthetic_ready(self) -> None:
        import pandas as pd

        rows = (
            _synthetic_rows(30, split="discovery")
            + _synthetic_rows(30, split="holdout")
            + _synthetic_rows(30, split="live_validation")
        )
        for row in rows:
            row["outcome"] = "win"
        policy_splits = {
            "discovery": sorted({row["day"] for row in rows if row["split"] == "discovery"}),
            "holdout": sorted({row["day"] for row in rows if row["split"] == "holdout"}),
            "live_validation": sorted(
                {row["day"] for row in rows if row["split"] == "live_validation"}
            ),
        }
        all_dates = sorted({day for days in policy_splits.values() for day in days})
        tick_rows = []
        for day in all_dates:
            base = pd.Timestamp(day, tz="UTC").timestamp()
            for hour in (1, 2):
                tick_rows.append(
                    {"received_at_ms": (base + hour * 3600.0) * 1000.0, "price": 1.0}
                )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parquet_path = root / "XAUUSD_op.parquet"
            pd.DataFrame(rows).to_parquet(parquet_path, index=False)
            tick_path = root / "ticks.csv"
            pd.DataFrame(tick_rows).to_csv(tick_path, index=False)
            policy = {
                "schema_version": "1.0.0",
                "asset": "XAUUSD_op",
                "payout": 0.86,
                "breakeven": BREAKEVEN,
                "splits": policy_splits,
                "active_hour": {
                    "coverage": {
                        split: {
                            "source": "synthetic_tick_file",
                            "path": str(tick_path),
                        }
                        for split in policy_splits
                    }
                },
            }
            policy_path = root / "search-policy.json"
            policy_path.write_text(json.dumps(policy), encoding="utf-8")
            schedule = TradingSchedule.from_mapping(
                {
                    "timezone_offset_hours": 0,
                    "weekly": {
                        day: [["00:00", "23:59"]]
                        for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
                    },
                }
            )
            v2_profiles_mod._COVERAGE_BREAKDOWN_CACHE.clear()
            with mock.patch.object(
                validation_mod, "load_search_policy", return_value=policy
            ), mock.patch.object(
                v2_profiles_mod, "lane_schedule", return_value=schedule
            ):
                report = validation_mod.check_search(
                    "XAUUSD_op", parquet_path=parquet_path
                )
            self.assertTrue(report["infrastructure_ready"])
            self.assertTrue(report["ready"], report["reasons"])
            self.assertTrue(report["discovery"]["final_table_clears_breakeven"])
            self.assertGreater(report["discovery"]["raw_rows"], 0)
            self.assertIn("max_oof_probability", report["discovery"])


class SearchAndValidationTest(unittest.TestCase):
    def test_search_is_discovery_only_and_reports_infeasible_honestly(self) -> None:
        import pandas as pd

        from tools.manual.search import search_profiles

        rows = _synthetic_rows()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "discovery_only.parquet"
            pd.DataFrame(rows).to_parquet(path, index=False)
            original = pd.read_parquet
            calls = []

            def guarded(*args, **kwargs):
                calls.append(kwargs.get("filters"))
                return original(*args, **kwargs)

            with mock.patch.object(pd, "read_parquet", side_effect=guarded):
                report = search_profiles(
                    path,
                    payout=0.86,
                    report_write=False,
                    write_profiles=False,
                )
        self.assertTrue(calls)
        self.assertEqual([("split", "==", "discovery")], calls[0])
        self.assertEqual(len(rows), report["discovery"]["raw_rows"])
        self.assertNotIn("holdout", report["discovery"])
        # The honest synthetic fit lands below break-even, so no profile can
        # pass the no-below-break-even band rule.
        for tier in ("conservative", "balanced", "aggressive"):
            self.assertFalse(report["profiles"][tier]["feasible"])

    def test_validation_reads_profiles_without_mutating_them(self) -> None:
        import pandas as pd

        rows = (
            _synthetic_rows(60, split="discovery")
            + _synthetic_rows(60, split="holdout")
            + _synthetic_rows(60, split="live_validation")
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_root = root / "config" / "manual"
            profile_dir = config_root / "XAUUSD_op"
            profile_dir.mkdir(parents=True)
            profile_path = profile_dir / "balanced.json"
            profile_path.write_text(
                json.dumps(_fixture_payload(), indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            before = profile_path.read_bytes()
            parquet_path = root / "all.parquet"
            pd.DataFrame(rows).to_parquet(parquet_path, index=False)
            analysis_root = root / "analysis"
            with mock.patch.object(
                validation_mod, "MANUAL_CONFIG_ROOT", config_root
            ), mock.patch.object(
                validation_mod, "ANALYSIS_ROOT", analysis_root
            ):
                report = validation_mod.validate_profiles(
                    parquet_path,
                    asset="XAUUSD_op",
                    payout=0.86,
                    write=True,
                )
            self.assertEqual(before, profile_path.read_bytes())
            self.assertFalse(report["written_by_validation"])
            self.assertIn("balanced", report["profiles"])
            self.assertTrue(
                (analysis_root / "XAUUSD_op" / "profile_validation.json").is_file()
            )
            self.assertTrue(
                (analysis_root / "XAUUSD_op" / "profile_validation.md").is_file()
            )
            self.assertEqual(
                {"discovery", "holdout", "live_validation"},
                set(report["profiles"]["balanced"]["splits"]),
            )


if __name__ == "__main__":
    unittest.main()
