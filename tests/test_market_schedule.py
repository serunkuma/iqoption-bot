"""Weekly market-hours schedule and runner gating."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from engines.market.schedule import TradingSchedule
from settings import load_settings


def us2000_schedule() -> TradingSchedule:
    return TradingSchedule.from_mapping(
        {
            "timezone_offset_hours": 3.0,
            "entry_buffer_seconds": 60,
            "weekly": {
                "mon": [["03:00", "23:59"]],
                "tue": [["00:00", "01:00"], ["02:00", "23:59"]],
                "wed": [["00:00", "01:00"], ["02:00", "23:59"]],
                "thu": [["00:00", "01:00"], ["02:00", "23:59"]],
                "fri": [["00:00", "01:00"], ["02:00", "23:59"]],
                "sat": [],
                "sun": [],
            },
        }
    )


def ts(text: str) -> float:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp()


class MarketScheduleTest(unittest.TestCase):
    def setUp(self) -> None:
        self.schedule = us2000_schedule()

    def test_monday_open_and_daily_break_local_offset(self) -> None:
        # Local is UTC+3. Monday opens 03:00 local = 00:00 UTC.
        self.assertTrue(self.schedule.is_open(ts("2026-12-14T00:00:00")))
        # Monday 23:59:30 local = 20:59:30 UTC: open but inside the 60s buffer.
        self.assertTrue(self.schedule.is_open(ts("2026-12-14T20:59:30")))
        self.assertTrue(self.schedule.entry_allowed(ts("2026-12-14T20:57:00")))
        self.assertFalse(self.schedule.entry_allowed(ts("2026-12-14T20:59:30")))
        # Tuesday 00:00-01:00 local = Monday 21:00-22:00 UTC.
        self.assertTrue(self.schedule.is_open(ts("2026-12-14T21:00:00")))
        # Tuesday 01:00-02:00 local = Monday 22:00-23:00 UTC closed.
        self.assertFalse(self.schedule.is_open(ts("2026-12-14T22:00:00")))
        self.assertFalse(self.schedule.is_open(ts("2026-12-14T22:30:00")))
        # Tuesday 02:00 local = Monday 23:00 UTC open again.
        self.assertTrue(self.schedule.is_open(ts("2026-12-14T23:00:00")))
        self.assertTrue(self.schedule.entry_allowed(ts("2026-12-14T23:00:00")))

    def test_saturday_and_sunday_are_closed(self) -> None:
        self.assertFalse(self.schedule.is_open(ts("2026-12-19T12:00:00")))
        self.assertFalse(self.schedule.is_open(ts("2026-12-20T12:00:00")))

    def test_seconds_since_open_resets_watchdog_after_reopen(self) -> None:
        open_time = ts("2026-12-14T23:00:00")
        self.assertEqual(0.0, self.schedule.seconds_since_open(open_time))
        self.assertEqual(120.0, self.schedule.seconds_since_open(open_time + 120))
        self.assertIsNone(self.schedule.seconds_since_open(ts("2026-12-14T22:30:00")))

    def test_invalid_schedule_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            TradingSchedule.from_mapping(
                {"weekly": {"mon": [["10:00", "09:00"]]}}
            )
        with self.assertRaises(ValueError):
            TradingSchedule.from_mapping(
                {"weekly": {"funday": [["00:00", "01:00"]]}}
            )
        with self.assertRaises(ValueError):
            TradingSchedule.from_mapping({"timezone": "UTC", "weekly": {}})

    def test_repository_settings_carry_the_us2000_schedule(self) -> None:
        settings = load_settings("settings.json")
        schedule = settings.with_lane("US2000_N").asset.schedule
        self.assertIsNotNone(schedule)
        assert schedule is not None
        self.assertEqual(180, schedule.offset_minutes)
        self.assertEqual(60.0, schedule.entry_buffer_seconds)
        self.assertFalse(schedule.is_open(ts("2026-12-14T22:30:00")))
        self.assertTrue(schedule.is_open(ts("2026-12-14T23:00:00")))


if __name__ == "__main__":
    unittest.main()
