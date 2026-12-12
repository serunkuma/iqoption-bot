"""Tests for fetched-history storage: CSVs, checkpoints, coverage, merge, split."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tools.history_data.models import FetchResult, Tick
from tools.history_data.storage import (
    checkpoint_path,
    coverage_summary,
    describe_history,
    iter_range_files,
    load_checkpoint,
    merge_history_files,
    range_filename,
    range_path,
    read_history_csv,
    save_checkpoint,
    split_history_by_day,
    write_history_csv,
    write_session_manifest,
)

DAY = 86400


def ticks(start: int, count: int, step: int = 60, base: float = 100.0) -> list[Tick]:
    return [Tick(timestamp=start + index * step, price=base + index) for index in range(count)]


class CsvTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_write_and_read_round_trip(self) -> None:
        path = range_path(self.root, "BTCUSD_otc", DAY, DAY + 3600)
        write_history_csv(path, ticks(DAY, 3), asset="BTCUSD_otc")

        rows = path.read_text(encoding="utf-8").splitlines()
        self.assertEqual("timestamp,price,asset,provenance", rows[0])
        self.assertEqual(4, len(rows))
        self.assertIn(",broker_seed", rows[1])

        loaded = read_history_csv(path)
        self.assertEqual(3, len(loaded))
        self.assertEqual(DAY, loaded[0].timestamp)

    def test_no_temporary_file_remains(self) -> None:
        path = range_path(self.root, "BTCUSD_otc", DAY, DAY + 60)
        write_history_csv(path, ticks(DAY, 1), asset="BTCUSD_otc")
        self.assertEqual([], list(path.parent.glob("*.tmp")))

    def test_filename_contains_range(self) -> None:
        name = range_filename("BTCUSD_otc", DAY, DAY + 3600)
        self.assertTrue(name.startswith("BTCUSD_otc_"))
        self.assertTrue(name.endswith("_ticks.csv"))

    def test_missing_columns_are_skipped(self) -> None:
        path = self.root / "bad.csv"
        path.write_text("timestamp,price\n100,2.5\n", encoding="utf-8")
        self.assertEqual(1, len(read_history_csv(path)))


class CheckpointTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_missing_checkpoint_is_empty(self) -> None:
        self.assertEqual({}, load_checkpoint(self.root, "BTCUSD_otc"))

    def test_save_merges_fields(self) -> None:
        save_checkpoint(self.root, "BTCUSD_otc", last_successful_anchor=100)
        save_checkpoint(self.root, "BTCUSD_otc", earliest_available=50)
        payload = load_checkpoint(self.root, "BTCUSD_otc")
        self.assertEqual(100, payload["last_successful_anchor"])
        self.assertEqual(50, payload["earliest_available"])

    def test_none_values_are_not_written(self) -> None:
        save_checkpoint(self.root, "BTCUSD_otc", last_error=None)
        self.assertNotIn("last_error", load_checkpoint(self.root, "BTCUSD_otc"))

    def test_corrupt_checkpoint_is_ignored(self) -> None:
        path = checkpoint_path(self.root, "BTCUSD_otc")
        path.parent.mkdir(parents=True)
        path.write_text("{not json", encoding="utf-8")
        self.assertEqual({}, load_checkpoint(self.root, "BTCUSD_otc"))


class CoverageTest(unittest.TestCase):
    def test_empty(self) -> None:
        coverage = coverage_summary([])
        self.assertEqual(0, coverage.ticks)
        self.assertIsNone(coverage.first)

    def test_span_and_gaps(self) -> None:
        coverage = coverage_summary(ticks(DAY, 3, step=60))
        self.assertEqual(3, coverage.ticks)
        self.assertEqual(120, coverage.span_seconds)
        self.assertEqual(60, coverage.max_gap_seconds)

    def test_duplicates_counted(self) -> None:
        data = [Tick(timestamp=DAY, price=1.0), Tick(timestamp=DAY, price=1.0)]
        self.assertEqual(1, coverage_summary(data).duplicates)


class MergeAndSplitTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def seed(self) -> None:
        write_history_csv(
            range_path(self.root, "BTCUSD_otc", DAY, DAY + 7200),
            ticks(DAY, 3),
            asset="BTCUSD_otc",
        )
        write_history_csv(
            range_path(self.root, "BTCUSD_otc", DAY + 7200, DAY + 10800),
            ticks(DAY + 7200, 2),
            asset="BTCUSD_otc",
        )

    def test_merge_dedupes_and_sorts(self) -> None:
        self.seed()
        path, count = merge_history_files(
            self.root, "BTCUSD_otc", DAY, DAY + 10800
        )
        self.assertEqual(5, count)
        loaded = read_history_csv(path)
        self.assertEqual(sorted(tick.timestamp for tick in loaded), [t.timestamp for t in loaded])

    def test_merge_respects_range(self) -> None:
        self.seed()
        _, count = merge_history_files(self.root, "BTCUSD_otc", DAY, DAY + 60)
        self.assertEqual(1, count)

    def test_split_writes_one_file_per_day(self) -> None:
        self.seed()
        rows = split_history_by_day(self.root, "BTCUSD_otc", DAY, DAY + 2 * DAY)
        self.assertEqual(1, len(rows))
        self.assertTrue(Path(rows[0]["path"]).is_file())

    def test_merged_file_is_not_re_read_as_source(self) -> None:
        self.seed()
        merge_history_files(self.root, "BTCUSD_otc", DAY, DAY + 10800)
        coverage = coverage_summary(
            tick
            for path in iter_range_files(self.root, "BTCUSD_otc")
            for tick in read_history_csv(path)
        )
        self.assertEqual(5, coverage.ticks)
        self.assertEqual(0, coverage.duplicates)

    def test_split_without_data_returns_empty(self) -> None:
        self.assertEqual([], split_history_by_day(self.root, "BTCUSD_otc", DAY, DAY + DAY))


class DescribeTest(unittest.TestCase):
    def test_describe_mentions_asset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            text = "\n".join(describe_history(tmp, "BTCUSD_otc"))
        self.assertIn("BTCUSD_otc", text)
        self.assertIn("rows", text)


class ManifestTest(unittest.TestCase):
    def test_manifest_records_result_and_coverage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            result = FetchResult(
                asset="BTCUSD_otc",
                requested_start=DAY,
                requested_end=DAY + 3600,
                ticks=ticks(DAY, 2),
                pages=1,
                status="completed",
                actual_first=DAY,
                actual_last=DAY + 60,
            )
            path = write_session_manifest(
                tmp_path / "m.json",
                result,
                page_size=100,
                pace_seconds=0.2,
                window="all hours",
            )
            payload = json.loads(path.read_text(encoding="utf-8"))

        self.assertEqual("completed", payload["result"]["status"])
        self.assertEqual(2, payload["coverage"]["ticks"])
        self.assertEqual("all hours", payload["session_window"])


if __name__ == "__main__":
    unittest.main()
