"""Append-only order journal.

The intent is written and fsynced **before** a frame is sent, so a crash can
never leave an unaccounted live position.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional


class OrderJournal:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def record(self, event: str, payload: Mapping[str, Any]) -> None:
        line = {
            "t": datetime.now(timezone.utc).isoformat(),
            "event": event,
            **dict(payload),
        }
        with self.path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def last_event(self, event: str) -> Optional[dict[str, Any]]:
        if not self.path.is_file():
            return None
        found: Optional[dict[str, Any]] = None
        with self.path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(record, dict) and record.get("event") == event:
                    found = record
        return found
