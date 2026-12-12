"""Models for the data-history tool: capture config and fetched history."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from engines.storage.dataset import CAPTURE_COLUMNS, SCHEMA_VERSION
from engines.market.assets import AssetRegistry
from settings import Settings, SettingsError

DEFAULT_FLUSH_ROWS = 10_000
DEFAULT_FLUSH_SECONDS = 60.0
DEFAULT_STATUS_SECONDS = 15.0

DEFAULT_PAGE_SIZE = 1000
DEFAULT_MAX_PAGES = 10_000
DEFAULT_PACE_SECONDS = 0.2
DEFAULT_TIMEOUT_SECONDS = 30.0

PROVENANCE_LIVE = "live"
PROVENANCE_BROKER = "broker_seed"


def new_capture_id(asset: str) -> str:
    """Return a sortable, filesystem-safe identifier for one capture session."""

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    raw = f"{stamp}-{asset}"
    return "".join(char if char.isalnum() or char in "-_." else "_" for char in raw)


@dataclass(frozen=True)
class CaptureConfig:
    """Everything one live capture session needs."""

    settings: Settings
    symbol: str
    history_root: Path
    run_id: str
    expected_active_id: Optional[str] = None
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
            "symbol": self.symbol,
            "expected_active_id": self.expected_active_id,
            "run_id": self.run_id,
            "root": str(self.history_root),
            "columns": list(CAPTURE_COLUMNS),
            "schema_version": SCHEMA_VERSION,
            "flush_rows": self.flush_rows,
            "flush_seconds": self.flush_seconds,
            "receiver": f"{self.receiver_host}:{self.receiver_port}",
        }


@dataclass(frozen=True, order=True)
class Tick:
    """One historical price point, in UTC epoch seconds."""

    timestamp: int
    price: float

    def __post_init__(self) -> None:
        if not isinstance(self.timestamp, int) or self.timestamp <= 0:
            raise ValueError("tick timestamp must be a positive integer")
        if not isinstance(self.price, (int, float)) or self.price <= 0:
            raise ValueError("tick price must be positive")


@dataclass
class FetchResult:
    """Outcome of one range fetch."""

    asset: str
    requested_start: int
    requested_end: int
    ticks: list[Tick] = field(default_factory=list)
    pages: int = 0
    status: str = "empty"
    actual_first: Optional[int] = None
    actual_last: Optional[int] = None
    errors: list[str] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.ticks)

    @property
    def actual_span(self) -> int:
        if self.actual_first is None or self.actual_last is None:
            return 0
        return max(0, self.actual_last - self.actual_first)

    @property
    def requested_span(self) -> int:
        return max(0, self.requested_end - self.requested_start)

    @property
    def coverage_ratio(self) -> float:
        if self.requested_span == 0:
            return 0.0
        return min(1.0, self.actual_span / self.requested_span)

    def to_dict(self) -> dict[str, Any]:
        return {
            "asset": self.asset,
            "requested_start": self.requested_start,
            "requested_end": self.requested_end,
            "count": self.count,
            "pages": self.pages,
            "status": self.status,
            "actual_first": self.actual_first,
            "actual_last": self.actual_last,
            "actual_span": self.actual_span,
            "coverage_ratio": round(self.coverage_ratio, 4),
            "errors": list(self.errors),
        }


@dataclass(frozen=True)
class ProbeResult:
    """How far back the broker actually serves data for one asset."""

    asset: str
    days: int
    ticks: int
    earliest: Optional[int]
    error: Optional[str] = None

    @property
    def available(self) -> bool:
        return self.error is None and self.ticks > 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "asset": self.asset,
            "days": self.days,
            "ticks": self.ticks,
            "earliest": self.earliest,
            "available": self.available,
            "error": self.error,
        }


def resolve_expected_active_id(
    settings: Settings,
    override: Optional[str | int],
    registry: Optional[AssetRegistry] = None,
) -> Optional[str]:
    """Resolve the numeric id used to filter the socket.

    Precedence: CLI override, then the pinned ``asset.active_id``, then the
    catalogue. ``None`` means "the catalogue will decide", which is valid as long
    as the registry knows the symbol.
    """

    if override is not None and str(override).strip():
        return str(override).strip()

    if settings.asset.active_id is not None:
        return str(settings.asset.active_id)

    if registry is not None:
        resolved = registry.id_for(settings.asset.symbol)
        if resolved:
            return resolved

    return None
