"""JSONL journals for signals, trades, and ticks."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping, Optional, TextIO


class JsonlJournal:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._handle: TextIO = self.path.open(
            "a",
            encoding="utf-8",
            newline="\n",
        )

    def write(self, row: Mapping[str, Any]) -> None:
        self._handle.write(json.dumps(row, sort_keys=True, default=str) + "\n")
        self._handle.flush()

    def close(self) -> None:
        self._handle.close()


class RunJournals:
    def __init__(self, run_dir: Path, *, include_ticks: bool = True) -> None:
        run_dir = Path(run_dir)
        self.events = JsonlJournal(run_dir / "events.jsonl")
        self.signals = JsonlJournal(run_dir / "signals.jsonl")
        self.trades = JsonlJournal(run_dir / "trades.jsonl")
        self.ticks: Optional[JsonlJournal] = (
            JsonlJournal(run_dir / "ticks.jsonl") if include_ticks else None
        )

    def close(self) -> None:
        for journal in (self.events, self.signals, self.trades, self.ticks):
            if journal is not None:
                journal.close()
