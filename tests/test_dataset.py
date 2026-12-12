"""Tests for the CSV history store."""

from __future__ import annotations

import csv
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from engines.storage.dataset import (
    CAPTURE_COLUMNS,
    CaptureRow,
    DatasetError,
    DatasetWriter,
    iter_rows,
    read_status,
    utc_date,
)


def stamp(day: int, hour: int = 10, minute: int = 0) -> int:
    return int(
        datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc).timestamp() * 1000
    )


class DatasetWriterTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def writer(self, **kwargs) -> DatasetWriter:
        return DatasetWriter(
            root=self.root,
            asset="BTCUSD_otc",
            run_id="run-1",
            flush_rows=kwargs.pop("flush_rows", 10_000),
            flush_seconds=kwargs.pop("flush_seconds", 3600.0),
            **kwargs,
        )

    def test_flush_writes_header_and_rows(self) -> None:
        writer = self.writer()
        writer.write(timestamp_ms=stamp(12), price=100.5, sequence=1, active_id=76)
        writer.write(timestamp_ms=stamp(12, minute=1), price=100.75, sequence=2, active_id=76)
        parts = writer.flush()

        self.assertEqual(1, len(parts))
        with parts[0].open(encoding="utf-8", newline="") as handle:
            rows = list(csv.reader(handle))
        self.assertEqual(list(CAPTURE_COLUMNS), rows[0])
        self.assertEqual(3, len(rows))
        self.assertEqual("100.5", rows[1][1])
        self.assertEqual("76", rows[1][4])

    def test_partition_path_uses_asset_and_utc_date(self) -> None:
        writer = self.writer()
        writer.write(timestamp_ms=stamp(12), price=1.0, sequence=1, active_id=1)
        part = writer.flush()[0]
        self.assertEqual(
            self.root / "BTCUSD_otc" / "2026-12-12" / "part-0000.csv", part
        )

    def test_two_dates_become_two_partitions(self) -> None:
        writer = self.writer()
        writer.write(timestamp_ms=stamp(12), price=1.0, sequence=1, active_id=1)
        writer.write(timestamp_ms=stamp(13), price=1.0, sequence=2, active_id=1)
        parts = writer.flush()
        self.assertEqual(2, len(parts))
        self.assertEqual({"2026-12-12", "2026-12-13"}, {path.parent.name for path in parts})

    def test_rotation_creates_sequential_parts(self) -> None:
        writer = self.writer(flush_rows=2)
        for index in range(5):
            writer.write(
                timestamp_ms=stamp(12, minute=index),
                price=1.0,
                sequence=index + 1,
                active_id=1,
            )
        writer.close()

        names = sorted(path.name for path in self.root.glob("BTCUSD_otc/*/part-*.csv"))
        self.assertEqual(
            ["part-0000.csv", "part-0001.csv", "part-0002.csv"], names
        )

    def test_temporary_files_are_not_counted(self) -> None:
        writer = self.writer()
        writer.write(timestamp_ms=stamp(12), price=1.0, sequence=1, active_id=1)
        writer.flush()
        leftover = self.root / "BTCUSD_otc" / "2026-12-12" / "part-0009.csv.tmp"
        leftover.write_text("partial", encoding="utf-8")

        status = read_status(self.root)
        self.assertEqual(1, status.parts)
        self.assertEqual(1, status.rows)

    def test_duplicate_sequence_is_skipped(self) -> None:
        writer = self.writer()
        self.assertTrue(
            writer.write(timestamp_ms=stamp(12), price=1.0, sequence=1, active_id=1)
        )
        self.assertFalse(
            writer.write(timestamp_ms=stamp(12), price=2.0, sequence=1, active_id=1)
        )
        self.assertEqual(1, writer.duplicates_skipped)
        writer.flush()
        self.assertEqual(1, read_status(self.root).rows)

    def test_repeated_price_is_preserved(self) -> None:
        writer = self.writer()
        writer.write(timestamp_ms=stamp(12), price=1.0, sequence=1, active_id=1)
        writer.write(timestamp_ms=stamp(12), price=1.0, sequence=2, active_id=1)
        writer.flush()
        self.assertEqual(2, read_status(self.root).rows)

    def test_status_reports_span_and_assets(self) -> None:
        writer = self.writer()
        writer.write(timestamp_ms=stamp(12, hour=10), price=1.0, sequence=1, active_id=1)
        writer.write(timestamp_ms=stamp(12, hour=12), price=1.0, sequence=2, active_id=1)
        writer.close()

        status = read_status(self.root)
        self.assertEqual(2, status.rows)
        self.assertEqual({"BTCUSD_otc": 2}, dict(status.assets))
        self.assertEqual(stamp(12, hour=10), status.first_timestamp_ms)
        self.assertEqual(stamp(12, hour=12), status.last_timestamp_ms)

    def test_manifest_records_parts(self) -> None:
        writer = self.writer()
        writer.write(timestamp_ms=stamp(12), price=1.0, sequence=1, active_id=1)
        writer.flush()
        manifest = json.loads(
            (self.root / "BTCUSD_otc" / "2026-12-12" / "MANIFEST.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(1, manifest["rows"])
        self.assertIn("part-0000.csv", manifest["parts"])

    def test_closed_writer_refuses_writes(self) -> None:
        writer = self.writer()
        writer.close()
        with self.assertRaises(DatasetError):
            writer.write(timestamp_ms=stamp(12), price=1.0, sequence=1, active_id=1)

    def test_empty_flush_is_harmless(self) -> None:
        writer = self.writer()
        self.assertEqual([], writer.flush())
        self.assertEqual(0, read_status(self.root).rows)

    def test_iter_rows_round_trips(self) -> None:
        writer = self.writer()
        writer.write(timestamp_ms=stamp(12), price=42.25, sequence=7, active_id=76)
        writer.close()

        rows = list(iter_rows(self.root, "BTCUSD_otc"))
        self.assertEqual(1, len(rows))
        self.assertEqual("42.25", rows[0]["price"])
        self.assertEqual("live", rows[0]["provenance"])
        self.assertEqual("run-1", rows[0]["run_id"])


class CaptureRowTest(unittest.TestCase):
    def test_invalid_price_is_rejected(self) -> None:
        with self.assertRaises(DatasetError):
            CaptureRow(timestamp_ms=1, price=0.0, sequence=1, asset="BTCUSD_otc", active_id="1")

    def test_invalid_sequence_is_rejected(self) -> None:
        with self.assertRaises(DatasetError):
            CaptureRow(timestamp_ms=1, price=1.0, sequence=0, asset="BTCUSD_otc", active_id="1")

    def test_unknown_provenance_is_rejected(self) -> None:
        with self.assertRaises(DatasetError):
            CaptureRow(
                timestamp_ms=1,
                price=1.0,
                sequence=1,
                asset="BTCUSD_otc",
                active_id="1",
                provenance="guess",
            )

    def test_date_is_utc(self) -> None:
        self.assertEqual("2026-12-12", utc_date(stamp(12)))


if __name__ == "__main__":
    unittest.main()
