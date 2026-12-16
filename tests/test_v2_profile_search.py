"""Tests for neutral v2 profile calibration, search, simulation, and validation."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools.manual import validation as validation_mod
from tools.manual.v2_profiles import (
    BREAKEVEN,
    active_hours,
    bands_from_floor,
    fit_calibration,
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
            rows, asset="XAUUSD_op", playbook_ids=["pb-test", "pb-other"]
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
        self.assertTrue(all("_v2_oof_probability" in row for row in enriched))
        self.assertEqual(480, calibration["day_blocked_oof"]["n"])
        self.assertEqual(4, len(calibration["day_blocked_oof"]["days"]))
        self.assertTrue(calibration["calibration_sha256"])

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
