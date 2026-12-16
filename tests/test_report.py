"""Run report construction, rendering, and reconciliation tests."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from engines.reporting.run_report import build_report, write_report


def _write(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for row in rows:
            handle.write(json.dumps(row) + "\n")


class RunReportTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.run_dir = Path(self._tmp.name) / "runs" / "run-1"
        self.run_dir.mkdir(parents=True)
        (self.run_dir / "run.json").write_text(
            json.dumps(
                {
                    "run_id": "run-1",
                    "mode": "demo",
                    "asset": {"symbol": "BCHUSD_otc"},
                    "signal": {"engine": "cycle_driven", "mode": "rule"},
                    "started_at": "2026-12-14T10:00:00+00:00",
                    "finished_at": "2026-12-14T10:05:00+00:00",
                }
            ),
            encoding="utf-8",
        )
        _write(
            self.run_dir / "signals.jsonl",
            [{"timestamp": 1.0}, {"timestamp": 2.0}],
        )
        _write(
            self.run_dir / "events.jsonl",
            [
                {"kind": "order_intent"},
                {"kind": "order_confirmed"},
                {"kind": "settlement"},
            ],
        )
        self.ledger_dir = Path(self._tmp.name) / "ledger" / "paper" / "run-1"
        _write(
            self.ledger_dir / "candidates.jsonl",
            [
                {"admitted": True, "reason": "admitted", "feature_schema_version": "2.0.0"},
                {"admitted": False, "reason": "no_streak", "feature_schema_version": "2.0.0"},
                {"admitted": False, "reason": "no_streak", "feature_schema_version": "2.0.0"},
            ],
        )
        _write(
            self.run_dir / "trades.jsonl",
            [
                {"trade_id": "t1", "event": "open", "status": "open"},
                {
                    "trade_id": "t1",
                    "event": "settlement",
                    "mode": "demo",
                    "status": "settled",
                    "outcome": "win",
                    "profit": 0.86,
                    "stake": 1.0,
                    "payout": 0.86,
                    "entry_time": 1000.0,
                    "settlement_time": 1060.0,
                    "broker_option_id": 501,
                    "signal_context": {"signal_timestamp": 999.5},
                },
                {
                    "trade_id": "t2",
                    "mode": "demo",
                    "status": "unresolved_broker",
                    "outcome": None,
                    "profit": 0.0,
                    "stake": 1.0,
                    "payout": 0.86,
                    "entry_time": 1100.0,
                    "broker_option_id": 502,
                },
            ],
        )
        self.broker_journal = Path(self._tmp.name) / "orders.jsonl"
        _write(
            self.broker_journal,
            [
                {"event": "confirmed", "option_id": 501, "request_id": 1},
                {"event": "settlement", "option_id": 501, "result": "win", "net": 0.86},
                {"event": "confirmed", "option_id": 502, "request_id": 2},
            ],
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_summary_and_reconciliation(self) -> None:
        report = build_report(self.run_dir, broker_journal=self.broker_journal, ledger_dir=self.ledger_dir)
        self.assertEqual("run-1", report.run_id)
        self.assertEqual("demo", report.mode)
        self.assertEqual(2, report.signals)
        self.assertEqual(1, report.orders_intent)
        self.assertEqual(2, report.trades_total)
        self.assertEqual(1, report.resolved)
        self.assertEqual(1, report.unresolved)
        self.assertEqual(1, report.wins)
        self.assertAlmostEqual(1.0, report.win_rate)
        self.assertAlmostEqual(0.86, report.net)
        self.assertAlmostEqual(0.86, report.ev_per_trade)
        self.assertEqual(2, report.reconciliation["confirmed"])
        self.assertEqual(1, report.reconciliation["settlements"])
        self.assertEqual([], report.issues)
        self.assertAlmostEqual(0.5, report.avg_fill_delay_seconds)
        self.assertEqual(3, report.candidates["total"])
        self.assertEqual(1, report.candidates["admitted"])
        self.assertEqual(2, report.candidates["rejected"])
        self.assertEqual(2, report.candidates["reasons"]["no_streak"])

    def test_flags_open_live_order_without_settlement(self) -> None:
        live_run = Path(self._tmp.name) / "runs" / "live-run"
        live_run.mkdir()
        (live_run / "run.json").write_text(
            json.dumps(
                {
                    "run_id": "live-run",
                    "mode": "live",
                    "asset": {"symbol": "US2000_N"},
                    "signal": {"engine": "event_driven", "mode": "trained"},
                    "started_at": "2026-12-15T09:00:00+00:00",
                    "finished_at": "2026-12-15T09:10:00+00:00",
                }
            ),
            encoding="utf-8",
        )
        _write(
            live_run / "trades.jsonl",
            [
                {
                    "trade_id": "live-open-1",
                    "event": "open",
                    "mode": "live",
                    "status": "open",
                    "outcome": None,
                    "profit": None,
                    "stake": 1.0,
                    "payout": 0.86,
                    "entry_time": 1000.0,
                    "broker_option_id": 9001,
                    "signal_context": {"signal_timestamp": 999.0},
                }
            ],
        )
        journal = Path(self._tmp.name) / "live-orders.jsonl"
        _write(
            journal,
            [{"event": "confirmed", "option_id": 9001, "request_id": 1}],
        )
        report = build_report(live_run, broker_journal=journal)
        kinds = [issue.kind for issue in report.issues]
        self.assertIn("missing_settlement", kinds)
        self.assertEqual(1, report.reconciliation["unmatched_confirmed"])
        self.assertEqual([9001], report.reconciliation["unmatched_confirmed_ids"])

    def test_reports_a_profit_mismatch(self) -> None:
        _write(
            self.broker_journal,
            [
                {"event": "confirmed", "option_id": 501, "request_id": 1},
                {"event": "settlement", "option_id": 501, "result": "win", "net": 0.5},
                {"event": "confirmed", "option_id": 502, "request_id": 2},
            ],
        )
        report = build_report(self.run_dir, broker_journal=self.broker_journal, ledger_dir=self.ledger_dir)
        kinds = [issue.kind for issue in report.issues]
        self.assertIn("profit_mismatch", kinds)

    def test_renders_and_writes(self) -> None:
        report = build_report(self.run_dir, broker_journal=self.broker_journal, ledger_dir=self.ledger_dir)
        markdown = report.render_markdown()
        self.assertIn("# Run run-1", markdown)
        self.assertIn("Win rate", markdown)
        html = report.render_html()
        self.assertIn("<!doctype html>", html)
        self.assertIn("Run run-1", html)
        paths = write_report(self.run_dir, report)
        for key in ("json", "markdown", "html"):
            self.assertTrue(Path(paths[key]).is_file())
        payload = json.loads((self.run_dir / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(1, payload["summary"]["wins"])


if __name__ == "__main__":
    unittest.main()
