"""Run store and journal tests."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from engines.storage.candidates import build_candidate_ledger
from engines.storage.journals import RunJournals
from engines.storage.runs import RunStore
from tests.paper_helpers import write_settings


class StorageTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_run_store_and_journals(self) -> None:
        store = RunStore(self.root / "runs", "run-1")
        store.write_run({"status": "starting"})
        store.update_status({"status": "running", "ticks": 3})
        self.assertEqual(
            "starting",
            json.loads(store.run_path.read_text(encoding="utf-8"))["status"],
        )
        self.assertEqual(
            3,
            json.loads(store.status_path.read_text(encoding="utf-8"))["ticks"],
        )

        journals = RunJournals(store.run_dir, include_ticks=True)
        journals.signals.write({"direction": "CALL"})
        journals.trades.write({"event": "open"})
        journals.ticks.write({"price": 100.0})
        journals.close()
        for name in ("signals.jsonl", "trades.jsonl", "ticks.jsonl"):
            self.assertTrue((store.run_dir / name).is_file())
            self.assertEqual(
                1,
                len((store.run_dir / name).read_text(encoding="utf-8").splitlines()),
            )

    def test_candidate_ledger_writes_under_iq_root(self) -> None:
        settings = write_settings(self.root)
        ledger = build_candidate_ledger(
            settings,
            run_id="run-1",
            settings_hash="hash",
            feature_schema_version="5.0.0",
        )
        try:
            directory = (
                settings.storage.ledger_root
                / "paper"
                / "run-1"
                / "lanes"
                / "BTCUSD_otc"
            )
            self.assertTrue((directory / "ledger.json").is_file())
            self.assertTrue((directory / "candidates.jsonl").is_file())
            self.assertTrue((directory / "labels.jsonl").is_file())
            metadata = json.loads(
                (directory / "ledger.json").read_text(encoding="utf-8")
            )
            self.assertEqual("BTCUSD_otc", metadata["lane"])
            self.assertEqual(["BTCUSD_otc"], metadata["assets"])
            self.assertEqual(3, metadata["ledger_schema_version"])
        finally:
            ledger.close()


if __name__ == "__main__":
    unittest.main()
