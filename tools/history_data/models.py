"""Capture configuration and identifiers for the data-history tool."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from engines.storage.dataset import CAPTURE_COLUMNS, SCHEMA_VERSION
from settings import Settings, SettingsError

DEFAULT_FLUSH_ROWS = 10_000
DEFAULT_FLUSH_SECONDS = 60.0
DEFAULT_STATUS_SECONDS = 15.0


def new_capture_id(asset: str) -> str:
    """Return a sortable, filesystem-safe identifier for one capture session."""

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    raw = f"{stamp}-{asset}"
    return "".join(char if char.isalnum() or char in "-_." else "_" for char in raw)


@dataclass(frozen=True)
class CaptureConfig:
    """Everything one capture session needs."""

    settings: Settings
    asset: str
    active_id: str
    history_root: Path
    run_id: str
    flush_rows: int = DEFAULT_FLUSH_ROWS
    flush_seconds: float = DEFAULT_FLUSH_SECONDS
    status_seconds: float = DEFAULT_STATUS_SECONDS

    @property
    def receiver_host(self) -> str:
        return self.settings.receiver.host

    @property
    def receiver_port(self) -> int:
        return self.settings.receiver.port

    def describe(self) -> dict[str, Any]:
        return {
            "asset": self.asset,
            "active_id": self.active_id,
            "run_id": self.run_id,
            "root": str(self.history_root),
            "columns": list(CAPTURE_COLUMNS),
            "schema_version": SCHEMA_VERSION,
            "flush_rows": self.flush_rows,
            "flush_seconds": self.flush_seconds,
            "receiver": f"{self.receiver_host}:{self.receiver_port}",
        }


def resolve_active_id(
    settings: Settings,
    override: Optional[str | int],
) -> str:
    """Return the pinned ``active_id`` or fail with an actionable message."""

    if override is not None and str(override).strip():
        return str(override).strip()

    if settings.asset.active_id is not None:
        return str(settings.asset.active_id)

    raise SettingsError(
        "asset.active_id is not set; run `python runner.py asset-discover` "
        "and pin it in settings.json, or pass --active-id"
    )
