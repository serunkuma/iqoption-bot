"""Tests for UTC range and session-window helpers."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from tools.history_data.dates import (
    SessionWindow,
    build_window,
    format_duration,
    iter_chunks,
    parse_time_window,
    parse_timestamp,
    parse_weekdays,
    plan_chunks,
    resolve_range,
    weekday_name,
)


def ts(year: int, month: int, day: int, hour: int = 0) -> int:
    return int(datetime(year, month, day, hour, tzinfo=timezone.utc).timestamp())


NOW = ts(2026, 12, 12, 12)


class ParseTimestampTest(unittest.TestCase):
    def test_iso_date(self) -> None:
        self.assertEqual(ts(2026, 12, 1), parse_timestamp("2026-12-01"))

    def test_iso_with_z(self) -> None:
        self.assertEqual(ts(2026, 12, 1, 6), parse_timestamp("2026-12-01T06:00:00Z"))

    def test_epoch_seconds(self) -> None:
        self.assertEqual(1764547200, parse_timestamp("1764547200"))

    def test_invalid_raises(self) -> None:
        with self.assertRaises(ValueError):
            parse_timestamp("not-a-date")


class ResolveRangeTest(unittest.TestCase):
    def test_hours_lookback(self) -> None:
        start, end = resolve_range(hours=6, now=NOW)
        self.assertEqual(NOW, end)
        self.assertEqual(NOW - 6 * 3600, start)

    def test_days_lookback(self) -> None:
        start, end = resolve_range(days=2, now=NOW)
        self.assertEqual(NOW - 2 * 86400, start)

    def test_explicit_start_and_end(self) -> None:
        start, end = resolve_range(
            start="2026-12-01", end="2026-12-02", now=NOW
        )
        self.assertEqual(ts(2026, 12, 1), start)
        self.assertEqual(ts(2026, 12, 2), end)

    def test_end_defaults_to_now(self) -> None:
        _, end = resolve_range(start="2026-12-01", now=NOW)
        self.assertEqual(NOW, end)

    def test_future_end_is_clamped(self) -> None:
        _, end = resolve_range(start="2026-12-01", end="2027-01-01", now=NOW)
        self.assertEqual(NOW, end)

    def test_hours_and_days_together_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            resolve_range(hours=1, days=1, now=NOW)

    def test_missing_range_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            resolve_range(now=NOW)

    def test_max_days_is_enforced(self) -> None:
        with self.assertRaises(ValueError):
            resolve_range(days=60, max_days=31, now=NOW)

    def test_start_after_end_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            resolve_range(start="2026-12-02", end="2026-12-01", now=NOW)


class WeekdayTest(unittest.TestCase):
    def test_range(self) -> None:
        self.assertEqual(frozenset({0, 1, 2, 3, 4}), parse_weekdays("mon-fri"))

    def test_list(self) -> None:
        self.assertEqual(frozenset({5, 6}), parse_weekdays("sat,sun"))

    def test_numeric(self) -> None:
        self.assertEqual(frozenset({1, 2, 3}), parse_weekdays("1-3"))

    def test_wrapping_range(self) -> None:
        self.assertEqual(frozenset({5, 6, 0}), parse_weekdays("sat-mon"))

    def test_empty(self) -> None:
        self.assertEqual(frozenset(), parse_weekdays(None))

    def test_invalid(self) -> None:
        with self.assertRaises(ValueError):
            parse_weekdays("funday")


class TimeWindowTest(unittest.TestCase):
    def test_parse(self) -> None:
        self.assertEqual((7 * 60, 18 * 60), parse_time_window("07:00-18:00"))

    def test_default_is_full_day(self) -> None:
        self.assertEqual((0, 1440), parse_time_window(None))

    def test_equal_bounds_rejected(self) -> None:
        with self.assertRaises(ValueError):
            parse_time_window("07:00-07:00")

    def test_bad_format(self) -> None:
        with self.assertRaises(ValueError):
            parse_time_window("7am-6pm")


class SessionWindowTest(unittest.TestCase):
    def test_inactive_allows_everything(self) -> None:
        window = SessionWindow()
        self.assertFalse(window.active)
        self.assertTrue(window.allows(NOW))

    def test_weekday_filter(self) -> None:
        # 2026-12-12 is a Saturday.
        self.assertEqual("sat", weekday_name(NOW))
        weekend = build_window(weekdays="sat,sun")
        weekday_only = build_window(weekdays="mon-fri")
        self.assertTrue(weekend.allows(NOW))
        self.assertFalse(weekday_only.allows(NOW))

    def test_time_window_filter(self) -> None:
        window = build_window(time_window="12:00-18:00")
        self.assertTrue(window.allows(ts(2026, 12, 12, 13)))
        self.assertFalse(window.allows(ts(2026, 12, 12, 6)))

    def test_window_wrapping_past_midnight(self) -> None:
        window = build_window(time_window="22:00-02:00")
        self.assertTrue(window.allows(ts(2026, 12, 12, 23)))
        self.assertTrue(window.allows(ts(2026, 12, 12, 1)))
        self.assertFalse(window.allows(ts(2026, 12, 12, 12)))

    def test_describe(self) -> None:
        self.assertEqual("all hours", SessionWindow().describe())
        self.assertIn("mon,tue", build_window("mon-fri", "07:00-18:00").describe())


class ChunkTest(unittest.TestCase):
    def test_iter_chunks_covers_range(self) -> None:
        chunks = list(iter_chunks(0, 10, 4))
        self.assertEqual([(0, 4), (4, 8), (8, 10)], chunks)

    def test_plan_chunks_filters_by_window(self) -> None:
        start, end = ts(2026, 12, 12), ts(2026, 12, 14)
        weekend_only = build_window(weekdays="sat,sun")
        selected = plan_chunks(start, end, window=weekend_only, chunk_seconds=86400)
        days = [datetime.fromtimestamp(a, tz=timezone.utc).day for a, _ in selected]
        self.assertEqual([12, 13], days)

    def test_plan_chunks_rejects_empty_window(self) -> None:
        weekday_only = build_window(weekdays="mon-fri")
        selected = plan_chunks(
            ts(2026, 12, 12), ts(2026, 12, 13), window=weekday_only, chunk_seconds=86400
        )
        self.assertEqual([], selected)


class FormatTest(unittest.TestCase):
    def test_duration(self) -> None:
        self.assertEqual("1h 30m", format_duration(5400))
        self.assertEqual("5m 0s", format_duration(300))
        self.assertEqual("45s", format_duration(45))


if __name__ == "__main__":
    unittest.main()
