"""Compact runtime telemetry: heartbeat, event lines, and the event journal."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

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
    ) -> None:
        self.run_store = run_store
        self.logger = logger
        self.events = events

    def heartbeat(self, payload: Mapping[str, Any]) -> None:
        self.run_store.update_status(payload)
        self.logger.info("[STATUS] %s", _format_fields(payload))

    def finish(self, payload: Mapping[str, Any]) -> None:
        """Write the final status so ``status.json`` is not left 'running'."""

        self.run_store.update_status(payload)
        self.logger.info("[STATUS] %s", _format_fields(payload))

    def event(self, kind: str, **fields: Any) -> None:
        if self.events is not None:
            self.events.write(
                {
                    "t": datetime.now(timezone.utc).isoformat(),
                    "kind": kind,
                    **fields,
                }
            )
        self.logger.info("[%s] %s", kind.upper(), _format_fields(fields))
