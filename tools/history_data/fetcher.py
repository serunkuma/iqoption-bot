"""Pagination for broker history.

Paging is transport-agnostic: a source returns one page of ticks ending before an
anchor. Everything above it — pacing, timeouts, early stop, window filtering,
dedupe — is shared, so the wire protocol only has to answer "give me the page
before this timestamp".
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Callable, Optional, Protocol, Sequence

from .dates import SessionWindow, now_ts
from .models import Tick, FetchResult, ProbeResult


class ProtocolUnknown(RuntimeError):
    """The wire request frame has not been discovered yet."""


class HistoryResponseError(ValueError):
    """A history response could not be parsed."""


class HistorySource(Protocol):
    """One page of history, newest anchor first."""

    async def page(
        self,
        asset: str,
        *,
        end_ts: int,
        page_index: int,
        page_size: int,
    ) -> tuple[list[Tick], bool]:
        """Return ``(ticks, more_available)`` for ticks strictly before ``end_ts``."""


ProgressCallback = Callable[[FetchResult, int], None]


def _dedupe(ticks: Sequence[Tick]) -> list[Tick]:
    unique: dict[tuple[int, float], Tick] = {}
    for tick in ticks:
        unique[(tick.timestamp, tick.price)] = tick
    return sorted(unique.values())


async def fetch_range(
    source: HistorySource,
    asset: str,
    start: int,
    end: int,
    *,
    page_size: int,
    max_pages: int,
    timeout: float,
    pace_seconds: float = 0.0,
    window: Optional[SessionWindow] = None,
    progress: Optional[ProgressCallback] = None,
) -> FetchResult:
    """Walk backwards from ``end`` until the anchor passes ``start``."""

    if page_size <= 0:
        raise ValueError("page_size must be positive")
    if max_pages <= 0:
        raise ValueError("max_pages must be positive")

    result = FetchResult(asset=asset, requested_start=start, requested_end=end)
    collected: list[Tick] = []
    anchor = end

    for page_index in range(max_pages):
        try:
            ticks, more = await asyncio.wait_for(
                source.page(
                    asset,
                    end_ts=anchor,
                    page_index=page_index,
                    page_size=page_size,
                ),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            result.errors.append(f"page {page_index}: timeout after {timeout:g}s")
            break
        except HistoryResponseError as exc:
            result.errors.append(f"page {page_index}: {exc}")
            break

        if not ticks:
            break

        oldest = min(tick.timestamp for tick in ticks)
        for tick in ticks:
            if not (start <= tick.timestamp < end):
                continue
            if window is not None and not window.allows(tick.timestamp):
                continue
            collected.append(tick)

        result.pages = page_index + 1
        if progress is not None:
            result.ticks = collected
            progress(result, result.pages)

        if oldest >= anchor:
            # The source did not move backwards; stop instead of looping.
            result.errors.append(f"page {page_index}: anchor did not advance")
            break
        anchor = oldest

        if anchor <= start or not more:
            break
        if pace_seconds > 0:
            await asyncio.sleep(pace_seconds)

    ticks = _dedupe(collected)
    result.ticks = ticks
    result.actual_first = ticks[0].timestamp if ticks else None
    result.actual_last = ticks[-1].timestamp if ticks else None
    if anchor <= start:
        result.status = "completed"
    elif ticks:
        result.status = "partial"
    else:
        result.status = "empty"
    return result


async def probe_retention(
    source: HistorySource,
    asset: str,
    days: Sequence[int],
    *,
    page_size: int,
    timeout: float,
) -> list[ProbeResult]:
    """Report how far back the source actually serves data."""

    results: list[ProbeResult] = []
    end = now_ts()
    for lookback in days:
        start = end - int(lookback) * 86400
        try:
            ticks, _ = await asyncio.wait_for(
                source.page(asset, end_ts=end, page_index=0, page_size=page_size),
                timeout=timeout,
            )
        except (asyncio.TimeoutError, HistoryResponseError) as exc:
            results.append(
                ProbeResult(
                    asset=asset,
                    days=int(lookback),
                    ticks=0,
                    earliest=None,
                    error=str(exc) or type(exc).__name__,
                )
            )
            continue
        usable = [tick for tick in ticks if tick.timestamp >= start]
        results.append(
            ProbeResult(
                asset=asset,
                days=int(lookback),
                ticks=len(usable),
                earliest=min(tick.timestamp for tick in usable) if usable else None,
            )
        )
    return results


@dataclass
class FakeHistorySource:
    """Deterministic source used by tests and by ``--dry-run`` demonstrations."""

    step_seconds: int = 60
    floor: Optional[int] = None
    base_price: float = 100.0
    calls: list[tuple[int, int]] = field(default_factory=list)

    async def page(
        self,
        asset: str,
        *,
        end_ts: int,
        page_index: int,
        page_size: int,
    ) -> tuple[list[Tick], bool]:
        self.calls.append((end_ts, page_index))
        ticks: list[Tick] = []
        cursor = int(end_ts) - self.step_seconds
        while len(ticks) < page_size:
            if self.floor is not None and cursor < self.floor:
                break
            if cursor <= 0:
                break
            price = round(self.base_price + (cursor % 17) * 0.01, 4)
            ticks.append(Tick(timestamp=cursor, price=price))
            cursor -= self.step_seconds
        more = bool(ticks) and (self.floor is None or cursor >= self.floor)
        return ticks, more
