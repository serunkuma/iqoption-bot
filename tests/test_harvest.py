"""Tests for turning a capture into candles and derived ticks."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tools.history_data.harvest import harvest_session, parse_capture
from tools.history_data.storage import candles_path, derived_path, read_candles, read_derived

BASE = 1_797_100_020  # aligned to a 60-second boundary
NOW = BASE + 3600


def request(request_id: str, active_id: int, size: int | None = 5) -> dict:
    body = {"active_id": active_id}
    if size is not None:
        body["size"] = size
    payload = {
        "name": "sendMessage",
        "request_id": request_id,
        "msg": {"name": "get-candles", "version": "2.0", "body": body},
    }
    return {
        "kind": "frame",
        "direction": "out",
        "name": "sendMessage",
        "payload": json.dumps(payload),
    }


def response(request_id: str, bars: list[dict]) -> dict:
    payload = {
        "request_id": request_id,
        "name": "candles",
        "status": 2000,
        "msg": {"candles": bars},
    }
    return {
        "kind": "frame",
        "direction": "in",
        "name": "candles",
        "payload": json.dumps(payload),
    }


def bar(start: int, size: int = 5, base: float = 100.0) -> dict:
    return {
        "id": start,
        "from": start,
        "to": start + size,
        "open": base,
        "close": base + 0.5,
        "min": base - 1,
        "max": base + 1,
        "volume": 0,
    }


def catalogue_frame() -> dict:
    payload = {
        "name": "underlying-list",
        "msg": {
            "items": [
                {"active_id": 2148, "name": "BCHUSD-OTC"},
                {"active_id": 824, "name": "BCHUSD"},
                {"active_id": 1, "name": "EURUSD-OTC"},
                {"active_id": 2, "name": "GBPUSD-OTC"},
                {"active_id": 3, "name": "USDJPY-OTC"},
            ]
        },
    }
    return {
        "kind": "frame",
        "direction": "in",
        "name": "underlying-list",
        "payload": json.dumps(payload),
    }


class ParseTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.capture = self.root / "capture" / "s1"
        self.capture.mkdir(parents=True)
        self.frames = self.capture / "frames.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, records: list[dict]) -> None:
        self.frames.write_text(
            "\n".join(json.dumps(record) for record in records) + "\n",
            encoding="utf-8",
        )

    def test_pairs_request_and_response_by_request_id(self) -> None:
        self.write([request("7", 2148), response("7", [bar(BASE), bar(BASE + 5)])])
        parsed = parse_capture(self.frames, now=NOW)
        self.assertEqual(1, parsed.requests)
        self.assertEqual(1, parsed.responses)
        self.assertEqual(2, len(parsed.candles[("2148", 5)]))

    def test_unmatched_response_is_ignored(self) -> None:
        self.write([response("99", [bar(BASE)])])
        parsed = parse_capture(self.frames, now=NOW)
        self.assertEqual(0, parsed.responses)
        self.assertEqual({}, parsed.candles)

    def test_forming_bar_is_dropped(self) -> None:
        self.write(
            [
                request("1", 2148),
                response("1", [bar(BASE), bar(NOW - 2)]),
            ]
        )
        parsed = parse_capture(self.frames, now=NOW)
        candles = parsed.candles[("2148", 5)]
        self.assertEqual([BASE], [candle.start for candle in candles])

    def test_size_is_inferred_when_the_request_omits_it(self) -> None:
        self.write(
            [
                request("1", 2148, size=None),
                response("1", [bar(BASE, size=60)]),
            ]
        )
        parsed = parse_capture(self.frames, now=NOW)
        self.assertIn(("2148", 60), parsed.candles)

    def test_malformed_frames_are_skipped(self) -> None:
        self.frames.write_text(
            json.dumps({"kind": "frame", "direction": "in", "payload": "not json"})
            + "\n",
            encoding="utf-8",
        )
        parsed = parse_capture(self.frames, now=NOW)
        self.assertEqual(0, parsed.requests)


class HarvestTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.capture = self.root / "capture" / "s1"
        self.capture.mkdir(parents=True)
        self.frames = self.capture / "frames.jsonl"
        self.store = self.root / "history"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, records: list[dict]) -> None:
        self.frames.write_text(
            "\n".join(json.dumps(record) for record in records) + "\n",
            encoding="utf-8",
        )

    def test_candles_are_named_from_the_catalogue(self) -> None:
        self.write(
            [
                catalogue_frame(),
                request("1", 2148),
                response("1", [bar(BASE), bar(BASE + 5)]),
            ]
        )
        report = harvest_session(self.frames, self.store, now=NOW)
        self.assertEqual(2, report.candles)
        self.assertIn("BCHUSD-OTC", report.assets)
        rows = read_candles(candles_path(self.store, "BCHUSD-OTC", 5))
        self.assertEqual(2, len(rows))

    def test_unknown_asset_falls_back_to_its_id(self) -> None:
        self.write([request("1", 999), response("1", [bar(BASE)])])
        report = harvest_session(self.frames, self.store, now=NOW)
        self.assertIn("asset_999", report.assets)

    def test_derived_ticks_are_written(self) -> None:
        self.write([request("1", 2148), response("1", [bar(BASE)])])
        harvest_session(self.frames, self.store, now=NOW)
        ticks = read_derived(derived_path(self.store, "asset_2148"))
        self.assertEqual(4, len(ticks))

    def test_derived_can_be_skipped(self) -> None:
        self.write([request("1", 2148), response("1", [bar(BASE)])])
        harvest_session(self.frames, self.store, now=NOW, derive=False)
        self.assertEqual([], list(self.store.rglob("derived-ticks.csv")))

    def test_rerun_does_not_duplicate(self) -> None:
        self.write([request("1", 2148), response("1", [bar(BASE)])])
        harvest_session(self.frames, self.store, now=NOW)
        harvest_session(self.frames, self.store, now=NOW)
        rows = read_candles(candles_path(self.store, "asset_2148", 5))
        self.assertEqual(1, len(rows))

    def test_empty_capture_explains_itself(self) -> None:
        self.write([{"kind": "session_start"}])
        report = harvest_session(self.frames, self.store, now=NOW)
        self.assertEqual(0, report.candles)
        self.assertTrue(any("scroll" in warning for warning in report.warnings))

    def test_requests_without_responses_warn(self) -> None:
        self.write([request("1", 2148)])
        report = harvest_session(self.frames, self.store, now=NOW)
        self.assertEqual(0, report.candles)
        self.assertTrue(any("no completed candles" in w for w in report.warnings))

    def test_rollup_validation_matches_exact_aggregation(self) -> None:
        fine = [bar(BASE + index * 5, size=5, base=100.0 + index) for index in range(12)]
        coarse = {
            "id": 1,
            "from": BASE,
            "to": BASE + 60,
            "open": fine[0]["open"],
            "close": fine[-1]["close"],
            "min": min(item["min"] for item in fine),
            "max": max(item["max"] for item in fine),
            "volume": 0,
        }
        self.write(
            [
                request("1", 2148, size=5),
                response("1", fine),
                request("2", 2148, size=60),
                response("2", [coarse]),
            ]
        )
        report = harvest_session(self.frames, self.store, now=NOW)
        self.assertIsNotNone(report.validation)
        self.assertIn("1/1 exact", report.validation)

    def test_rollup_reports_mismatch(self) -> None:
        fine = [bar(BASE + index * 5, size=5, base=100.0 + index) for index in range(12)]
        coarse = {
            "id": 1,
            "from": BASE,
            "to": BASE + 60,
            "open": 999.0,
            "close": 999.5,
            "min": 998.0,
            "max": 1000.0,
            "volume": 0,
        }
        self.write(
            [
                request("1", 2148, size=5),
                response("1", fine),
                request("2", 2148, size=60),
                response("2", [coarse]),
            ]
        )
        report = harvest_session(self.frames, self.store, now=NOW)
        self.assertIn("0/1 exact", report.validation)


if __name__ == "__main__":
    unittest.main()
