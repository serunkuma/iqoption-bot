"""Tests for friendly time-window resolution."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from tools.history_data.dates import (
    parse_duration,
    resolve_instant,
    resolve_range,
    resolve_window,
)


def ts(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp())


# 2026-12-13 is a Sunday.
NOW = ts(2026, 12, 13, 9, 34)


class DurationTest(unittest.TestCase):
    def test_units(self) -> None:
        self.assertEqual(90 * 60, parse_duration("90m"))
        self.assertEqual(12 * 3600, parse_duration("12h"))
        self.assertEqual(2 * 86400, parse_duration("2d"))
        self.assertEqual(604800, parse_duration("1w"))

    def test_invalid(self) -> None:
        with self.assertRaises(ValueError):
            parse_duration("soon")


class InstantTest(unittest.TestCase):
    def test_now(self) -> None:
        self.assertEqual(NOW, resolve_instant("now", NOW))

    def test_today_and_yesterday(self) -> None:
        self.assertEqual(ts(2026, 12, 13), resolve_instant("today", NOW))
        self.assertEqual(ts(2026, 12, 12), resolve_instant("yesterday", NOW))

    def test_weekday_is_most_recent(self) -> None:
        # Sunday -> most recent Friday is 2026-12-11.
        self.assertEqual(ts(2026, 12, 11), resolve_instant("friday", NOW))

    def test_friday_close(self) -> None:
        self.assertEqual(ts(2026, 12, 11, 22), resolve_instant("friday-close", NOW))

    def test_iso_date(self) -> None:
        self.assertEqual(ts(2026, 12, 1), resolve_instant("2026-12-01", NOW))

    def test_iso_datetime_with_z(self) -> None:
        self.assertEqual(
            ts(2026, 12, 1, 6), resolve_instant("2026-12-01T06:00:00Z", NOW)
        )

    def test_epoch(self) -> None:
        self.assertEqual(1764547200, resolve_instant("1764547200", NOW))

    def test_duration_is_relative_to_now(self) -> None:
        self.assertEqual(NOW - 12 * 3600, resolve_instant("12h", NOW))

    def test_invalid(self) -> None:
        with self.assertRaises(ValueError):
            resolve_instant("whenever", NOW)


class WindowTest(unittest.TestCase):
    def test_weekend_is_the_current_one_on_sunday(self) -> None:
        start, end = resolve_window("weekend", NOW)
        self.assertEqual(ts(2026, 12, 12), start)  # Saturday
        self.assertEqual(NOW, end)  # clamped to now

    def test_weekend_on_a_wednesday_uses_the_previous_one(self) -> None:
        wednesday = ts(2026, 12, 9, 12)
        start, end = resolve_window("weekend", wednesday)
        self.assertEqual(ts(2026, 12, 5), start)
        self.assertEqual(ts(2026, 12, 7), end)

    def test_asia_session_in_progress(self) -> None:
        start, end = resolve_window("asia", NOW)  # 09:34 is after 09:00
        self.assertEqual(ts(2026, 12, 13, 0), start)
        self.assertEqual(ts(2026, 12, 13, 9), end)

    def test_asia_session_before_it_starts(self) -> None:
        early = ts(2026, 12, 13, 1)
        start, end = resolve_window("asia", early)
        self.assertEqual(ts(2026, 12, 13, 0), start)
        self.assertEqual(early, end)  # clamped

    def test_yesterday_window(self) -> None:
        start, end = resolve_window("yesterday", NOW)
        self.assertEqual(ts(2026, 12, 12), start)
        self.assertEqual(ts(2026, 12, 13), end)

    def test_duration_window(self) -> None:
        start, end = resolve_window("12h", NOW)
        self.assertEqual(NOW - 12 * 3600, start)
        self.assertEqual(NOW, end)

    def test_invalid(self) -> None:
        with self.assertRaises(ValueError):
            resolve_window("sometime", NOW)


class RangeTest(unittest.TestCase):
    def test_last_sets_both_ends(self) -> None:
        start, end = resolve_range(last_text="12h", now=NOW)
        self.assertEqual(NOW - 12 * 3600, start)
        self.assertEqual(NOW, end)

    def test_from_only_defaults_end_to_now(self) -> None:
        start, end = resolve_range(from_text="yesterday", now=NOW)
        self.assertEqual(ts(2026, 12, 12), start)
        self.assertEqual(NOW, end)

    def test_from_window_uses_its_start_and_ends_now(self) -> None:
        start, end = resolve_range(from_text="weekend", now=NOW)
        self.assertEqual(ts(2026, 12, 12), start)
        self.assertEqual(NOW, end)

    def test_explicit_from_and_to(self) -> None:
        start, end = resolve_range(
            from_text="2026-12-01", to_text="2026-12-02", now=NOW
        )
        self.assertEqual(ts(2026, 12, 1), start)
        self.assertEqual(ts(2026, 12, 2), end)

    def test_last_with_from_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            resolve_range(from_text="yesterday", last_text="12h", now=NOW)

    def test_future_end_is_clamped(self) -> None:
        _, end = resolve_range(from_text="2026-12-01", to_text="2027-01-01", now=NOW)
        self.assertEqual(NOW, end)

    def test_start_after_end_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            resolve_range(from_text="2026-12-02", to_text="2026-12-01", now=NOW)


if __name__ == "__main__":
    unittest.main()
