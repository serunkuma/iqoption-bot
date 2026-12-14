"""Tests for the frame-log inspector."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from iqoption_api import inspect


def capture_frame(direction: str, payload: dict) -> dict:
    """The shape the history tool writes."""

    return {
        "kind": "frame",
        "direction": direction,
        "name": payload.get("name"),
        "payload": json.dumps(payload),
    }


def trade_frame(direction: str, payload: dict, t: float = 1.0) -> dict:
    """The shape ``trade buy --log-frames`` writes."""

    return {"t": t, "direction": direction, "payload": json.dumps(payload)}


ORDER = {
    "name": "sendMessage",
    "request_id": "900002",
    "msg": {
        "name": "binary-options.open-option",
        "version": "2.0",
        "body": {
            "active_id": 2148,
            "direction": "call",
            "price": 1,
            "value": 186361885,
            "profit_percent": 85,
            "expiration_size": 60,
            "expired": 1797170799,
        },
    },
}
OPTION = {
    "request_id": "900002",
    "name": "option",
    "msg": {
        "id": 14538502354,
        "type": "blitz",
        "act": 2148,
        "direction": "call",
        "price": 1,
        "value": 186.342105,
        "created": 1797170740,
        "exp": 1797170800,
        "profit_income": 185,
    },
}
SETTLED = {
    "name": "position-changed",
    "msg": {
        "raw_event": {
            "binary_options_option_changed1": {
                "option_id": 14538502354,
                "result": "loose",
                "amount": 1,
                "profit_amount": 0,
                "expiration_value": 185.582995,
            }
        }
    },
}
CANDLES = {
    "name": "sendMessage",
    "request_id": "7",
    "msg": {"name": "get-candles", "body": {"active_id": 2148}},
}
QUOTE = {
    "name": "trading-settings.blitz-option-trading-group-params-changed",
    "msg": {"profit_percent": 85},
}


class InspectorTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.log = self.root / "frames.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, records: list[dict], path: Path | None = None) -> Path:
        target = path or self.log
        target.write_text(
            "\n".join(json.dumps(record) for record in records) + "\n",
            encoding="utf-8",
        )
        return target

    def test_reads_both_log_shapes(self) -> None:
        self.write([capture_frame("out", ORDER), trade_frame("in", OPTION)])
        frames = inspect.read_frames(self.log)
        self.assertEqual(2, len(frames))
        self.assertEqual("binary-options.open-option", frames[0].name)
        self.assertEqual("option", frames[1].name)
        self.assertEqual("900002", frames[1].request_id)

    def test_millisecond_timestamps_become_seconds(self) -> None:
        record = capture_frame("out", ORDER)
        record["t_recv"] = 1797167065528
        self.write([record, trade_frame("in", OPTION, t=1797167065.0)])
        frames = inspect.read_frames(self.log)
        self.assertAlmostEqual(1797167065.528, frames[0].at)
        self.assertAlmostEqual(1797167065.0, frames[1].at)

    def test_skips_session_markers_and_junk(self) -> None:
        self.log.write_text(
            "\n".join(
                [
                    json.dumps({"kind": "session_start", "session": "s"}),
                    "not json",
                    json.dumps(capture_frame("out", ORDER)),
                    json.dumps({"kind": "session_end"}),
                ]
            ),
            encoding="utf-8",
        )
        self.assertEqual(1, len(inspect.read_frames(self.log)))

    def test_finds_the_order_request(self) -> None:
        self.write([capture_frame("out", CANDLES), capture_frame("out", ORDER)])
        found = inspect.order_requests(inspect.read_frames(self.log))
        self.assertEqual(1, len(found))
        self.assertEqual("900002", found[0].request_id)

    def test_ignores_candle_requests(self) -> None:
        self.write([capture_frame("out", CANDLES)])
        self.assertEqual([], inspect.order_requests(inspect.read_frames(self.log)))

    def test_pairs_the_reply_by_request_id(self) -> None:
        self.write([capture_frame("out", ORDER), capture_frame("in", OPTION)])
        found = inspect.replies(inspect.read_frames(self.log), "900002")
        self.assertEqual(1, len(found))
        self.assertEqual("option", found[0].name)

    def test_reply_for_another_request_is_ignored(self) -> None:
        self.write([capture_frame("out", ORDER), capture_frame("in", OPTION)])
        self.assertEqual([], inspect.replies(inspect.read_frames(self.log), "99"))

    def test_report_links_order_to_option_and_settlement(self) -> None:
        self.write(
            [
                capture_frame("out", ORDER),
                capture_frame("in", OPTION),
                capture_frame("in", SETTLED),
            ]
        )
        report = inspect.build_report(self.log)
        self.assertEqual(1, len(report.orders))
        record = report.orders[0]
        self.assertEqual(14538502354, record.option_id)
        self.assertEqual("loose", record.result)
        self.assertTrue(record.confirmed)
        self.assertIsNotNone(record.settlement)
        self.assertEqual(1, len(report.settled))

    def test_report_describes_an_unsettled_order(self) -> None:
        self.write([capture_frame("out", ORDER), capture_frame("in", OPTION)])
        record = inspect.build_report(self.log).orders[0]
        self.assertEqual("unsettled", record.outcome)
        self.assertIn("call", record.describe())
        self.assertIn("size=60s", record.describe())

    def test_report_marks_an_unconfirmed_order(self) -> None:
        self.write([capture_frame("out", ORDER)])
        record = inspect.build_report(self.log).orders[0]
        self.assertFalse(record.confirmed)
        self.assertEqual("unconfirmed", record.outcome)

    def test_settlement_for_another_option_is_not_attached(self) -> None:
        other = {
            "name": "position-changed",
            "msg": {
                "raw_event": {
                    "binary_options_option_changed1": {
                        "option_id": 1,
                        "result": "win",
                    }
                }
            },
        }
        self.write(
            [
                capture_frame("out", ORDER),
                capture_frame("in", OPTION),
                capture_frame("in", other),
            ]
        )
        record = inspect.build_report(self.log).orders[0]
        self.assertIsNone(record.settlement)

    def test_render_includes_request_reply_and_settlement(self) -> None:
        self.write(
            [
                capture_frame("out", ORDER),
                capture_frame("in", OPTION),
                capture_frame("in", SETTLED),
            ]
        )
        text = "\n".join(inspect.render(self.log))
        self.assertIn("binary-options.open-option", text)
        self.assertIn("--- reply ---", text)
        self.assertIn("--- settlement ---", text)
        self.assertIn("14538502354", text)

    def test_render_explains_an_empty_log(self) -> None:
        self.write([capture_frame("out", CANDLES)])
        text = "\n".join(inspect.render(self.log))
        self.assertIn("No order request in this log", text)

    def test_contains_order(self) -> None:
        self.write([capture_frame("out", CANDLES)])
        self.assertFalse(inspect.contains_order(self.log))
        self.write([capture_frame("out", CANDLES), capture_frame("out", ORDER)])
        self.assertTrue(inspect.contains_order(self.log))

    def test_contains_order_on_missing_file(self) -> None:
        self.assertFalse(inspect.contains_order(self.root / "nope.jsonl"))

    def test_name_counts(self) -> None:
        self.write(
            [
                trade_frame("in", OPTION),
                trade_frame("in", SETTLED),
                trade_frame("in", SETTLED),
            ]
        )
        report = inspect.build_report(self.log)
        lines = "\n".join(inspect.name_lines(report))
        self.assertIn("2  [in] position-changed", lines)
        self.assertIn("1  [in] option", lines)

    def test_payout_candidates(self) -> None:
        self.write([trade_frame("in", QUOTE), trade_frame("in", OPTION)])
        found = inspect.payout_candidates(inspect.read_frames(self.log))
        self.assertEqual(2, len(found))

    def test_grep_is_case_insensitive(self) -> None:
        self.write([trade_frame("in", QUOTE), trade_frame("in", SETTLED)])
        found = inspect.grep(inspect.read_frames(self.log), "PROFIT_PERCENT")
        self.assertEqual(1, len(found))
        self.assertIn("profit_percent", json.dumps(found[0].payload))
    def test_latest_log_prefers_the_newest_file(self) -> None:
        capture = self.root / "capture" / "s1" / "frames.jsonl"
        capture.parent.mkdir(parents=True)
        self.write([capture_frame("out", ORDER)], capture)
        trade = self.root / "trade" / "frames-20261213T170000.jsonl"
        trade.parent.mkdir(parents=True)
        self.write([trade_frame("in", OPTION)], trade)
        # Filesystem timestamps can share a clock tick; make the order explicit.
        older = trade.stat().st_mtime - 60
        os.utime(capture, (older, older))
        self.assertEqual(trade, inspect.latest_log(self.root))

    def test_latest_log_on_an_empty_tree(self) -> None:
        self.assertIsNone(inspect.latest_log(self.root))


if __name__ == "__main__":
    unittest.main()
