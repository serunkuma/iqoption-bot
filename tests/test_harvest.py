"""Tests for turning a capture into candles and derived ticks."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from tools.history_data.harvest import (
    build_candle_request,
    harvest_session,
    latest_state,
    parse_capture,
    response_summary,
)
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

    def test_registry_fallback_names_requested_symbol_without_catalogue(self) -> None:
        self.write([request("1", 1473), response("1", [bar(BASE)])])
        report = harvest_session(
            self.frames,
            self.store,
            now=NOW,
            symbol="US2000:N",
            fallback_name="US2000:N",
        )
        self.assertIn("US2000:N", report.assets)
        rows = read_candles(candles_path(self.store, "US2000:N", 5))
        self.assertEqual(1, len(rows))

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


class RequestTest(unittest.TestCase):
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

    def test_build_request_matches_the_page_shape(self) -> None:
        frame = build_candle_request(
            active_id=2148,
            size=60,
            from_id=100,
            to_id=119,
            request_id=900001,
            local_time=5,
        )
        self.assertEqual("sendMessage", frame["name"])
        self.assertEqual("900001", frame["request_id"])
        self.assertEqual("get-candles", frame["msg"]["name"])
        self.assertEqual("2.0", frame["msg"]["version"])
        body = frame["msg"]["body"]
        self.assertEqual(2148, body["active_id"])
        self.assertEqual(60, body["size"])
        self.assertEqual(100, body["from_id"])
        self.assertEqual(119, body["to_id"])
        self.assertTrue(body["only_closed"])

    def test_latest_state_uses_the_symbol(self) -> None:
        self.write(
            [
                catalogue_frame(),
                request("1", 2148, size=60),
                response("1", [bar(BASE + i * 60, size=60) for i in range(3)]),
                request("2", 824, size=60),
                response("2", [bar(BASE + 5000, size=60)]),
            ]
        )
        state = latest_state(self.frames, "BCHUSD_otc")
        assert state is not None
        self.assertEqual("2148", state["active_id"])
        self.assertEqual(3, state["candles"])
        self.assertEqual(BASE, state["oldest_id"])

    def test_latest_state_is_none_without_candles(self) -> None:
        self.write([{"kind": "session_start"}])
        self.assertIsNone(latest_state(self.frames, "BCHUSD_otc"))

    def test_latest_state_falls_back_to_a_live_candle_frame(self) -> None:
        payload = {
            "name": "candle-generated",
            "msg": {
                "active_id": 2148,
                "size": 5,
                "id": 555,
                "from": BASE,
                "to": BASE + 5,
            },
        }
        self.write(
            [
                catalogue_frame(),
                {
                    "kind": "frame",
                    "direction": "in",
                    "name": "candle-generated",
                    "payload": json.dumps(payload),
                },
            ]
        )
        state = latest_state(self.frames, "BCHUSD_otc")
        assert state is not None
        self.assertEqual("2148", state["active_id"])
        self.assertEqual(5, state["size"])
        self.assertEqual(556, state["oldest_id"])
        self.assertEqual(555, state["newest_id"])

    def test_latest_state_prefers_the_5s_chart_from_nested_sizes(self) -> None:
        payload = {
            "name": "candles-generated",
            "msg": {
                "active_id": 2148,
                "candles": {
                    "1": {"id": 11, "from": BASE, "to": BASE + 1},
                    "5": {"id": 77, "from": BASE, "to": BASE + 5},
                    "60": {"id": 999, "from": BASE, "to": BASE + 60},
                },
            },
        }
        self.write(
            [
                catalogue_frame(),
                {
                    "kind": "frame",
                    "direction": "in",
                    "name": "candles-generated",
                    "payload": json.dumps(payload),
                },
            ]
        )
        state = latest_state(self.frames, "BCHUSD_otc")
        assert state is not None
        self.assertEqual(5, state["size"])
        self.assertEqual(78, state["oldest_id"])

    def test_response_summary_finds_our_request(self) -> None:
        self.write(
            [
                request("900001", 2148, size=60),
                response("900001", [bar(BASE, size=60), bar(BASE + 60, size=60)]),
            ]
        )
        summary = response_summary(self.frames, 900001)
        assert summary is not None
        self.assertEqual(2, summary["count"])
        self.assertEqual(BASE, summary["first"])
        self.assertEqual(BASE + 60, summary["last"])

    def test_response_summary_is_none_when_absent(self) -> None:
        self.write([request("900001", 2148)])
        self.assertIsNone(response_summary(self.frames, 900001))

    def test_response_summary_reports_an_empty_list(self) -> None:
        self.write([response("900001", [])])
        summary = response_summary(self.frames, 900001)
        assert summary is not None
        self.assertEqual(0, summary["count"])


class BackfillLoopTest(unittest.TestCase):
    """The loop pages backwards until a stop condition."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.capture = self.root / "capture" / "s1"
        self.capture.mkdir(parents=True)
        self.frames = self.capture / "frames.jsonl"
        self.store = self.root / "history"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def seed(self) -> None:
        self.frames.write_text(
            "\n".join(
                json.dumps(record)
                for record in (
                    catalogue_frame(),
                    request("1", 2148, size=5),
                    response("1", [bar(BASE, size=5), bar(BASE + 5, size=5)]),
                )
            )
            + "\n",
            encoding="utf-8",
        )

    class FakeWriter:
        def __init__(self, path: Path) -> None:
            self.path = path
            self.candles = 1
            self.frames = 1

    class FakeServer:
        def __init__(self, path: Path, empty_after: int = 99, cap: int = 10**9) -> None:
            self.writer = BackfillLoopTest.FakeWriter(path)
            self.acks = 0
            self.sent = 0
            self.empty_after = empty_after
            self.cap = cap
            self.sizes: list[int] = []

        async def send_one(
            self, message: dict, *, active_id: int | None = None, client_id: int | None = None
        ) -> int:
            return await self.send_all(message)

        async def send_all(self, message: dict) -> int:
            frame = message["frame"]
            body = frame["msg"]["body"]
            request_id = frame["request_id"]
            self.sent += 1
            requested = body["to_id"] - body["from_id"] + 1
            self.sizes.append(requested)
            candles = []
            if self.sent <= self.empty_after:
                take = min(requested, self.cap)
                for offset in range(take):
                    candle_id = body["from_id"] + offset
                    start = candle_id * 5
                    candles.append(
                        {
                            "id": candle_id,
                            "from": start,
                            "to": start + 5,
                            "open": 100.0,
                            "close": 100.5,
                            "min": 99.0,
                            "max": 101.0,
                            "volume": 0,
                        }
                    )
            with self.writer.path.open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {
                            "kind": "frame",
                            "direction": "in",
                            "name": "candles",
                            "payload": json.dumps(
                                {
                                    "request_id": request_id,
                                    "name": "candles",
                                    "msg": {"candles": candles},
                                }
                            ),
                        }
                    )
                    + "\n"
                )
            return 1

    def test_pages_backwards_and_stops_at_the_limit(self) -> None:
        from tools.history_data.cli import _backfill_loop

        self.seed()
        server = self.FakeServer(self.frames)
        result = asyncio.run(
            _backfill_loop(
                server,
                "BCHUSD_otc",
                self.store,
                count=5,
                max_count=5,
                wait=1.0,
                max_requests=2,
                pace=0.0,
                target_start=None,
            )
        )
        self.assertEqual(2, result["requests"])
        self.assertEqual(10, result["candles"])
        self.assertEqual("request limit reached", result["stop"])

    def test_stops_when_the_broker_returns_nothing(self) -> None:
        from tools.history_data.cli import _backfill_loop

        self.seed()
        server = self.FakeServer(self.frames, empty_after=1)
        result = asyncio.run(
            _backfill_loop(
                server,
                "BCHUSD_otc",
                self.store,
                count=5,
                max_count=5,
                wait=1.0,
                max_requests=10,
                pace=0.0,
                target_start=None,
            )
        )
        self.assertEqual(2, result["requests"])
        self.assertEqual("broker returned no more candles", result["stop"])

    def test_stops_when_the_target_is_reached(self) -> None:
        from tools.history_data.cli import _backfill_loop

        self.seed()
        server = self.FakeServer(self.frames)
        result = asyncio.run(
            _backfill_loop(
                server,
                "BCHUSD_otc",
                self.store,
                count=5,
                max_count=5,
                wait=1.0,
                max_requests=100,
                pace=0.0,
                target_start=BASE,
            )
        )
        self.assertEqual("target reached", result["stop"])
        self.assertLessEqual(result["earliest"], BASE)

    def test_batch_grows_while_the_broker_answers_in_full(self) -> None:
        from tools.history_data.cli import _backfill_loop

        self.seed()
        server = self.FakeServer(self.frames)
        result = asyncio.run(
            _backfill_loop(
                server,
                "BCHUSD_otc",
                self.store,
                count=2,
                max_count=8,
                wait=1.0,
                max_requests=3,
                pace=0.0,
                target_start=None,
            )
        )
        self.assertEqual([2, 4, 8], server.sizes)
        self.assertEqual(8, result["batch"])
        self.assertEqual(14, result["candles"])

    def test_batch_plateaus_when_the_broker_truncates(self) -> None:
        from tools.history_data.cli import _backfill_loop

        self.seed()
        server = self.FakeServer(self.frames, cap=3)
        result = asyncio.run(
            _backfill_loop(
                server,
                "BCHUSD_otc",
                self.store,
                count=2,
                max_count=8,
                wait=1.0,
                max_requests=3,
                pace=0.0,
                target_start=None,
            )
        )
        self.assertEqual([2, 4, 4], server.sizes)


if __name__ == "__main__":
    unittest.main()
