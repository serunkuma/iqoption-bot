"""Compact runtime telemetry: heartbeat, event lines, and the event journal."""

from __future__ import annotations

import logging
from collections import deque
from datetime import datetime, timezone
from typing import Any, Deque, Dict, List, Mapping, Optional

from engines.storage.journals import JsonlJournal
from engines.storage.runs import RunStore


def _format_fields(fields: Mapping[str, Any]) -> str:
    parts = []
    for key, value in fields.items():
        if value is None:
            continue
        if isinstance(value, float):
            parts.append(f"{key}={value:.3f}")
        else:
            parts.append(f"{key}={value}")
    return " ".join(parts)


class StatusReporter:
    def __init__(
        self,
        run_store: RunStore,
        logger: logging.Logger,
        events: Optional[JsonlJournal] = None,
        *,
        recent_limit: int = 40,
    ) -> None:
        self.run_store = run_store
        self.logger = logger
        self.events = events
        self._recent: Deque[Dict[str, Any]] = deque(maxlen=max(1, recent_limit))

    def recent_events(self) -> List[Dict[str, Any]]:
        return [dict(row) for row in self._recent]

    def heartbeat(self, payload: Mapping[str, Any]) -> None:
        self.run_store.update_status(payload)
        self.logger.info("[STATUS] %s", _format_fields(payload))

    def finish(self, payload: Mapping[str, Any]) -> None:
        """Write the final status so ``status.json`` is not left 'running'."""

        self.run_store.update_status(payload)
        self.logger.info("[STATUS] %s", _format_fields(payload))

    def event(self, kind: str, **fields: Any) -> None:
        row = {
            "t": datetime.now(timezone.utc).isoformat(),
            "kind": kind,
            **fields,
        }
        self._recent.append(row)
        if self.events is not None:
            self.events.write(row)
        self.logger.info("[%s] %s", kind.upper(), _format_fields(fields))
