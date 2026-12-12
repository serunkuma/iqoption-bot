"""Compact paper runtime telemetry."""

from __future__ import annotations

import logging
from typing import Any, Mapping

from iqoption_bot.engines.storage.runs import RunStore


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
    def __init__(self, run_store: RunStore, logger: logging.Logger) -> None:
        self.run_store = run_store
        self.logger = logger

    def heartbeat(self, payload: Mapping[str, Any]) -> None:
        self.run_store.update_status(payload)
        self.logger.info("[STATUS] %s", _format_fields(payload))

    def event(self, kind: str, **fields: Any) -> None:
        self.logger.info("[%s] %s", kind.upper(), _format_fields(fields))
