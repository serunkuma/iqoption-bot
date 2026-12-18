"""Historical multi-lane label rebuild from data/ticks/{asset}."""

from __future__ import annotations

import csv
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from tools.labels.repair import repair_all


def _ts(*args) -> float:
    return datetime(*args, tzinfo=timezone.utc).timestamp()


def _write_jsonl(path: Path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8"
    )


def _read_jsonl(path: Path):
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _write_ticks(path: Path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["received_at_ms", "price", "bid", "ask", "sequence", "provenance"])
        for stamp, price in rows:
            writer.writerow([int(round(stamp * 1000)), price, price, price, 1, "live"])


class LabelRepairTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ledger_root = self.root / "event_ledger"
        self.decision_root = self.root / "decisions"
        self.tick_root = self.root / "ticks"
        self.run_root = self.root / "runs"
        self.backup_root = self.root / "backups"
        self.report_root = self.root / "analysis"
        self.base = _ts(2026, 12, 18, 5, 0, 0)
        self.day = "2026-12-18"

        _write_ticks(
            self.tick_root / "AAA" / f"{self.day}.csv",
            [
                (self.base + 60.4, 101.0),
                (self.base + 70.5, 100.0),
                (self.base + 85.0, 102.0),
            ],
        )
        _write_ticks(
            self.tick_root / "BBB" / f"{self.day}.csv",
            [
                (self.base + 60.3, 1999.0),
                (self.base + 60.4, 2000.0),
                (self.base + 70.1, 2000.0),
                (self.base + 70.5, 2001.0),
            ],
        )
        # Cross-midnight decision: entry 23:59:30, deadline next day 00:00:30.
        late = _ts(2026, 12, 18, 23, 59, 30)
        _write_ticks(
            self.tick_root / "AAA" / "2026-12-19.csv",
            [(late + 60.5, 100.5)],
        )

        run_id = "run-hist"
        ledger_dir = self.ledger_root / "demo" / run_id
        decision_dir = self.decision_root / "demo" / run_id
        ledger_dir.mkdir(parents=True)
        decision_dir.mkdir(parents=True)
        (ledger_dir / "ledger.json").write_text(
            json.dumps(
                {
                    "ledger_schema_version": 2,
                    "source": "demo",
                    "run_id": run_id,
                    "assets": ["AAA", "BBB"],
                }
            ),
            encoding="utf-8",
        )
        (decision_dir / "journal.json").write_text(
            json.dumps(
                {
                    "decision_journal_schema_version": "1.0.0",
                    "source": "demo",
                    "run_id": run_id,
                    "assets": ["AAA", "BBB"],
                }
            ),
            encoding="utf-8",
        )
        self.cand_rows = [
            {
                "candidate_id": "c-aaa",
                "asset": "AAA",
                "timestamp": self.base,
                "entry_price": 100.0,
                "pip_size": 0.1,
                "direction_code": 1,
                "direction": "CALL",
            },
            {
                "candidate_id": "c-bbb",
                "asset": "BBB",
                "timestamp": self.base,
                "entry_price": 2000.0,
                "pip_size": 1.0,
                "direction_code": -1,
                "direction": "PUT",
            },
        ]
        self.wrong_cand_labels = [
            {
                "candidate_id": "c-aaa",
                "expiry": 60,
                "price": 1999.0,
                "delta_price": 1899.0,
                "win": True,
                "missing": False,
            },
            {
                "candidate_id": "c-bbb",
                "expiry": 60,
                "price": 100.0,
                "delta_price": -1900.0,
                "win": False,
                "missing": False,
            },
        ]
        _write_jsonl(ledger_dir / "candidates.jsonl", self.cand_rows)
        _write_jsonl(ledger_dir / "labels.jsonl", self.wrong_cand_labels)

        self.dec_rows = [
            {
                "decision_id": "d-aaa",
                "candidate_id": "c-aaa",
                "asset": "AAA",
                "timestamp": self.base,
                "entry_price": 100.0,
                "direction_code": 1,
                "direction": "CALL",
            },
            {
                "decision_id": "d-bbb",
                "candidate_id": "c-bbb",
                "asset": "BBB",
                "timestamp": self.base,
                "entry_price": 2000.0,
                "direction_code": -1,
                "direction": "PUT",
            },
            {
                "decision_id": "d-draw",
                "candidate_id": "c-draw",
                "asset": "BBB",
                "timestamp": self.base + 10.0,
                "entry_price": 2000.0,
                "direction_code": 1,
                "direction": "CALL",
            },
            {
                "decision_id": "d-missing",
                "candidate_id": "c-missing",
                "asset": "AAA",
                "timestamp": self.base + 20.0,
                "entry_price": 100.0,
                "direction_code": 1,
                "direction": "CALL",
            },
            {
                "decision_id": "d-midnight",
                "candidate_id": "c-midnight",
                "asset": "AAA",
                "timestamp": late,
                "entry_price": 100.0,
                "direction_code": 1,
                "direction": "CALL",
            },
        ]
        self.wrong_dec_labels = [
            {
                "decision_id": row["decision_id"],
                "asset": "WRONG",
                "expiry_seconds": 60,
                "price": 1.0,
                "delta_price": 1.0,
                "win": True,
                "outcome": "win",
                "missing": False,
            }
            for row in self.dec_rows
        ]
        _write_jsonl(decision_dir / "decisions.jsonl", self.dec_rows)
        _write_jsonl(decision_dir / "labels.jsonl", self.wrong_dec_labels)
        _write_jsonl(
            self.run_root / run_id / "trades.jsonl",
            [
                {
                    "event": "settlement",
                    "outcome": "win",
                    "signal_context": {"candidate_id": "c-aaa"},
                },
                {
                    "event": "settlement",
                    "outcome": "win",
                    "signal_context": {"candidate_id": "c-bbb"},
                },
            ],
        )
        self.run_id = run_id
        self.ledger_dir = ledger_dir
        self.decision_dir = decision_dir

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _repair(self, *, apply: bool, force: bool = False):
        return repair_all(
            ledger_root=self.ledger_root,
            decision_root=self.decision_root,
            tick_root=self.tick_root,
            run_root=self.run_root,
            backup_root=self.backup_root,
            report_root=self.report_root,
            apply=apply,
            force=force,
        )

    def test_dry_run_previews_without_writing(self) -> None:
        before_cand = (self.ledger_dir / "labels.jsonl").read_bytes()
        before_dec = (self.decision_dir / "labels.jsonl").read_bytes()
        summary = self._repair(apply=False)
        self.assertEqual(2, summary["totals"]["runs_seen"])
        self.assertEqual(0, summary["totals"]["runs_applied"])
        self.assertEqual(before_cand, (self.ledger_dir / "labels.jsonl").read_bytes())
        self.assertEqual(before_dec, (self.decision_dir / "labels.jsonl").read_bytes())
        self.assertFalse(self.backup_root.exists())
        self.assertFalse(self.report_root.exists())
        ledger_result = next(r for r in summary["runs"] if r["kind"] == "ledger")
        self.assertEqual(2, ledger_result["rows"])
        self.assertEqual(2, ledger_result["resolved"])
        self.assertEqual(0, ledger_result["missing"])

    def test_apply_rebuilds_labels_from_own_asset_ticks_and_backs_up(self) -> None:
        before_cand = (self.ledger_dir / "labels.jsonl").read_text(encoding="utf-8")
        before_dec = (self.decision_dir / "labels.jsonl").read_text(encoding="utf-8")
        summary = self._repair(apply=True)
        self.assertEqual(2, summary["totals"]["runs_applied"])
        self.assertTrue(Path(summary["report_path"]).is_file())

        cand_labels = _read_jsonl(self.ledger_dir / "labels.jsonl")
        self.assertEqual(["c-bbb", "c-aaa"], [row["candidate_id"] for row in cand_labels])
        bbb, aaa = cand_labels
        self.assertEqual("AAA", aaa["asset"])
        self.assertEqual(101.0, aaa["price"])
        self.assertTrue(aaa["win"])
        self.assertTrue(aaa["repaired"])
        self.assertEqual("tick_store", aaa["label_source"])
        self.assertEqual("BBB", bbb["asset"])
        self.assertEqual(1999.0, bbb["price"])
        self.assertTrue(bbb["win"])
        self.assertEqual(-1.0, bbb["delta_price"])

        dec_labels = _read_jsonl(self.decision_dir / "labels.jsonl")
        by_id = {row["decision_id"]: row for row in dec_labels}
        self.assertEqual("win", by_id["d-aaa"]["outcome"])
        self.assertEqual(101.0, by_id["d-aaa"]["price"])
        self.assertEqual("AAA", by_id["d-aaa"]["asset"])
        self.assertEqual("win", by_id["d-bbb"]["outcome"])
        self.assertEqual("BBB", by_id["d-bbb"]["asset"])
        self.assertEqual("draw", by_id["d-draw"]["outcome"])
        self.assertIsNone(by_id["d-draw"]["win"])
        self.assertTrue(by_id["d-missing"]["missing"])
        self.assertIsNone(by_id["d-missing"]["outcome"])
        # Cross-midnight lookup used the next UTC day's tick file.
        self.assertEqual("win", by_id["d-midnight"]["outcome"])
        self.assertEqual(100.5, by_id["d-midnight"]["price"])

        ledger_meta = json.loads(
            (self.ledger_dir / "ledger.json").read_text(encoding="utf-8")
        )
        self.assertEqual("applied", ledger_meta["label_repair"]["status"])
        self.assertEqual(2, ledger_meta["label_repair"]["resolved"])
        journal_meta = json.loads(
            (self.decision_dir / "journal.json").read_text(encoding="utf-8")
        )
        self.assertEqual("applied", journal_meta["label_repair"]["status"])
        self.assertEqual(1, journal_meta["label_repair"]["draws"])
        self.assertEqual(2, journal_meta["label_repair"]["broker_check"]["compared"])
        self.assertEqual(2, journal_meta["label_repair"]["broker_check"]["matched"])
        # Original corrupt files are preserved in backups.
        backup_files = list(self.backup_root.rglob("labels.jsonl"))
        self.assertTrue(any(path.read_text(encoding="utf-8") == before_cand for path in backup_files))
        self.assertTrue(any(path.read_text(encoding="utf-8") == before_dec for path in backup_files))

    def test_repair_is_idempotent_unless_forced(self) -> None:
        self._repair(apply=True)
        second = self._repair(apply=True)
        self.assertTrue(
            all(item.get("skipped") == "already_repaired" for item in second["runs"])
        )
        self.assertEqual(0, second["totals"]["runs_applied"])
        forced = self._repair(apply=True, force=True)
        self.assertEqual(2, forced["totals"]["runs_applied"])

    def test_single_lane_labels_are_rebuilt_from_own_tick_store(self) -> None:
        run_id = "run-single"
        ledger_dir = self.ledger_root / "demo" / run_id
        ledger_dir.mkdir(parents=True)
        (ledger_dir / "ledger.json").write_text(
            json.dumps(
                {
                    "ledger_schema_version": 2,
                    "source": "demo",
                    "run_id": run_id,
                    "assets": ["AAA"],
                }
            ),
            encoding="utf-8",
        )
        _write_jsonl(
            ledger_dir / "candidates.jsonl",
            [
                {
                    "candidate_id": "c-single",
                    "asset": "AAA",
                    "timestamp": self.base,
                    "entry_price": 100.0,
                    "pip_size": 0.1,
                    "direction_code": 1,
                    "direction": "CALL",
                }
            ],
        )
        _write_jsonl(
            ledger_dir / "labels.jsonl",
            [
                {
                    "candidate_id": "c-single",
                    "asset": "AAA",
                    "expiry": 60,
                    "price": 2000.0,
                    "win": True,
                    "missing": False,
                }
            ],
        )
        summary = self._repair(apply=True)
        result = next(
            item
            for item in summary["runs"]
            if item["kind"] == "ledger" and item["run_id"] == run_id
        )
        self.assertTrue(result["applied"])
        labels = _read_jsonl(ledger_dir / "labels.jsonl")
        self.assertEqual(101.0, labels[0]["price"])
        self.assertTrue(labels[0]["win"])
        self.assertEqual("tick_store", labels[0]["label_source"])

    def test_repair_preserves_fixture_replay_labels_without_tick_coverage(self) -> None:
        run_id = "run-replay"
        ledger_dir = self.ledger_root / "paper" / run_id
        ledger_dir.mkdir(parents=True)
        old_ts = _ts(2026, 12, 1, 0, 0, 0)
        (ledger_dir / "ledger.json").write_text(
            json.dumps(
                {
                    "ledger_schema_version": 2,
                    "source": "paper",
                    "run_id": run_id,
                    "assets": ["AAA"],
                }
            ),
            encoding="utf-8",
        )
        _write_jsonl(
            ledger_dir / "candidates.jsonl",
            [
                {
                    "candidate_id": "c-replay",
                    "asset": "AAA",
                    "timestamp": old_ts,
                    "entry_price": 100.0,
                    "pip_size": 0.1,
                    "direction_code": 1,
                    "direction": "CALL",
                }
            ],
        )
        original = [
            {
                "candidate_id": "c-replay",
                "asset": "AAA",
                "expiry": 60,
                "price": 100.5,
                "delta_price": 0.5,
                "win": True,
                "missing": False,
            }
        ]
        _write_jsonl(ledger_dir / "labels.jsonl", original)
        before = (ledger_dir / "labels.jsonl").read_bytes()
        summary = self._repair(apply=True)
        result = next(
            item
            for item in summary["runs"]
            if item["kind"] == "ledger" and item["run_id"] == run_id
        )
        self.assertEqual("no_tick_coverage", result.get("skipped"))
        self.assertEqual(before, (ledger_dir / "labels.jsonl").read_bytes())
        self.assertNotIn(
            "label_repair",
            json.loads((ledger_dir / "ledger.json").read_text(encoding="utf-8")),
        )

    def test_repair_consolidates_staged_lane_run(self) -> None:
        run_id = "run-staged"
        for symbol, price, outcome in (
            ("AAA", 101.0, True),
            ("BBB", 1999.0, True),
        ):
            lane_dir = self.ledger_root / "demo" / run_id / "lanes" / symbol
            lane_dir.mkdir(parents=True)
            (lane_dir / "ledger.json").write_text(
                json.dumps(
                    {
                        "ledger_schema_version": 3,
                        "source": "demo",
                        "run_id": run_id,
                        "lane": symbol,
                        "assets": [symbol],
                    }
                ),
                encoding="utf-8",
            )
            direction = 1 if symbol == "AAA" else -1
            _write_jsonl(
                lane_dir / "candidates.jsonl",
                [
                    {
                        "candidate_id": f"c-{symbol}",
                        "asset": symbol,
                        "timestamp": self.base,
                        "entry_price": 100.0 if symbol == "AAA" else 2000.0,
                        "pip_size": 0.1 if symbol == "AAA" else 1.0,
                        "direction_code": direction,
                        "direction": "CALL" if direction == 1 else "PUT",
                    }
                ],
            )
            _write_jsonl(
                lane_dir / "labels.jsonl",
                [
                    {
                        "candidate_id": f"c-{symbol}",
                        "asset": symbol,
                        "expiry": 60,
                        "price": 1.0,
                        "win": False,
                        "missing": False,
                    }
                ],
            )
        summary = self._repair(apply=True)
        staged = next(r for r in summary["runs"] if r["run_id"] == run_id)
        self.assertTrue(staged["applied"])
        root_labels = _read_jsonl(
            self.ledger_root / "demo" / run_id / "labels.jsonl"
        )
        self.assertEqual(2, len(root_labels))
        self.assertEqual(["BBB", "AAA"], [row["asset"] for row in root_labels])
        self.assertEqual([1999.0, 101.0], [row["price"] for row in root_labels])
        self.assertTrue(all(row["win"] for row in root_labels))


if __name__ == "__main__":
    unittest.main()
