"""Event signal cooldown defaults and configuration tests."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from engines.signal.event_driven.calibration import EventDrivenCalibration
from engines.signal.event_driven.session_eval import simulate_placements


class SignalCooldownTest(unittest.TestCase):
    def test_default_signal_cooldown_is_sixty_seconds(self) -> None:
        calibration = EventDrivenCalibration.from_mapping(
            {"mode": "trained", "trained_manifest": "manifest.json"}
        )
        self.assertEqual(60.0, calibration.signal_cooldown_seconds)

    def test_cooldown_is_tunable_from_configuration(self) -> None:
        calibration = EventDrivenCalibration.from_mapping(
            {
                "mode": "trained",
                "trained_manifest": "manifest.json",
                "signal_cooldown_seconds": 30.0,
            }
        )
        self.assertEqual(30.0, calibration.signal_cooldown_seconds)
        with self.assertRaises(ValueError):
            EventDrivenCalibration.from_mapping(
                {
                    "mode": "trained",
                    "trained_manifest": "manifest.json",
                    "signal_cooldown_seconds": -1.0,
                }
            )

    def test_lane_configs_expose_signal_cooldown(self) -> None:
        settings_payload = json.loads(Path("settings.json").read_text(encoding="utf-8"))
        for name in ("trained_v4", "trained_v4_live"):
            self.assertEqual(
                60.0,
                settings_payload["signal_sets"][name].get("signal_cooldown_seconds"),
                name,
            )
        manual_scoring = json.loads(
            Path("config/manual/scoring.json").read_text(encoding="utf-8")
        )
        self.assertEqual(60.0, manual_scoring.get("signal_cooldown_seconds"))
        expected_profiles = {
            "balanced.json": 60.0,
            "trend_continuation.json": 45.0,
            "range_rotation.json": 75.0,
        }
        for filename, cooldown in expected_profiles.items():
            payload = json.loads(
                Path("config", "manual", filename).read_text(encoding="utf-8")
            )
            self.assertEqual(cooldown, payload.get("signal_cooldown_seconds"), filename)

    def test_simulate_placements_uses_sixty_second_default(self) -> None:
        rows = [
            {
                "timestamp": 1000.0,
                "passed": True,
                "event_id": 1,
                "trigger_level": "vah_3",
                "win": True,
                "side": -1,
                "reading": "rotation",
                "day": "2026-12-15",
                "hour_bucket": "asia",
                "probability": 0.6,
                "raw_score": 0.6,
            },
            {
                "timestamp": 1059.0,
                "passed": True,
                "event_id": 1,
                "trigger_level": "vah_3",
                "win": False,
                "side": 1,
                "reading": "rotation",
                "day": "2026-12-15",
                "hour_bucket": "asia",
                "probability": 0.6,
                "raw_score": 0.6,
            },
            {
                "timestamp": 1060.0,
                "passed": True,
                "event_id": 1,
                "trigger_level": "vah_3",
                "win": True,
                "side": -1,
                "reading": "rotation",
                "day": "2026-12-15",
                "hour_bucket": "asia",
                "probability": 0.6,
                "raw_score": 0.6,
            },
        ]
        result = simulate_placements(rows, payout=0.86, reentry_chain="none")
        self.assertEqual(60.0, result["cooldown_seconds"])
        self.assertEqual(2, result["placed"])
        self.assertEqual(1, result["skipped_cooldown"])

    def test_simulate_placements_honors_explicit_override(self) -> None:
        rows = [
            {
                "timestamp": 1000.0,
                "passed": True,
                "event_id": 1,
                "trigger_level": "vah_3",
                "win": True,
                "side": -1,
                "reading": "rotation",
                "day": "2026-12-15",
                "hour_bucket": "asia",
                "probability": 0.6,
                "raw_score": 0.6,
            },
            {
                "timestamp": 1060.0,
                "passed": True,
                "event_id": 1,
                "trigger_level": "vah_3",
                "win": True,
                "side": -1,
                "reading": "rotation",
                "day": "2026-12-15",
                "hour_bucket": "asia",
                "probability": 0.6,
                "raw_score": 0.6,
            },
        ]
        # At exactly +60s the default cooldown has expired; a 120s override blocks it.
        result = simulate_placements(
            rows, payout=0.86, cooldown_seconds=120.0, reentry_chain="none"
        )
        self.assertEqual(1, result["placed"])
        self.assertEqual(1, result["skipped_cooldown"])


if __name__ == "__main__":
    unittest.main()
