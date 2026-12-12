"""UTC range and session-window helpers for the history tool.

Mirrors the donor tool's ``dates.py``: one place that turns CLI arguments into a
UTC range, so every command agrees about what a range means.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterator, Literal, Optional, Tuple

DEFAULT_MAX_DAYS = 31

WEEKDAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
WEEKDAY_INDEX = {name: index for index, name in enumerate(WEEKDAY_NAMES)}


def now_ts() -> int:
    return int(datetime.now(timezone.utc).timestamp())


def parse_timestamp(value: str) -> int:
    """Parse ISO-8601, a date, or epoch seconds into UTC epoch seconds."""

    text = str(value).strip()
    if not text:
        raise ValueError("empty timestamp")
    try:
        return int(float(text))
    except ValueError:
        pass

    normalized = text.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(
            f"cannot parse date {value!r}; use YYYY-MM-DD, "
            "YYYY-MM-DDTHH:MM, or an epoch timestamp"
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def format_utc(timestamp: int) -> str:
    return datetime.fromtimestamp(int(timestamp), tz=timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S"
    )


def format_filename(timestamp: int) -> str:
    return datetime.fromtimestamp(int(timestamp), tz=timezone.utc).strftime(
        "%Y%m%dT%H%M%SZ"
    )


def format_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


@dataclass(frozen=True)
class SessionWindow:
    """A repeating UTC time-of-week filter.

    ``weekdays`` holds 0=Monday..6=Sunday. ``start_minute`` and ``end_minute``
    are minutes from midnight UTC. An empty window allows everything.
    """

    weekdays: frozenset[int] = frozenset()
    start_minute: int = 0
    end_minute: int = 24 * 60

    @property
    def active(self) -> bool:
        return bool(self.weekdays) or (self.start_minute, self.end_minute) != (0, 1440)

    def allows(self, timestamp: int) -> bool:
        if not self.active:
            return True
        moment = datetime.fromtimestamp(int(timestamp), tz=timezone.utc)
        if self.weekdays and moment.weekday() not in self.weekdays:
            return False
        minute = moment.hour * 60 + moment.minute
        if self.start_minute <= self.end_minute:
            return self.start_minute <= minute < self.end_minute
        # Window wraps past midnight.
        return minute >= self.start_minute or minute < self.end_minute

    def describe(self) -> str:
        if not self.active:
            return "all hours"
        if self.weekdays:
            days = ",".join(
                WEEKDAY_NAMES[index]
                for index in sorted(self.weekdays)
                if 0 <= index < len(WEEKDAY_NAMES)
            )
        else:
            days = "all days"
        return (
            f"{days} "
            f"{self.start_minute // 60:02d}:{self.start_minute % 60:02d}-"
            f"{self.end_minute // 60:02d}:{self.end_minute % 60:02d} UTC"
        )


def parse_weekdays(value: Optional[str]) -> frozenset[int]:
    """Parse ``mon-fri``, ``sat,sun``, or ``1-5`` into weekday indexes."""

    if not value or not str(value).strip():
        return frozenset()

    days: set[int] = set()
    for token in str(value).replace(" ", "").split(","):
        if not token:
            continue
        if "-" in token:
            start_text, end_text = token.split("-", 1)
            start = _weekday_index(start_text)
            end = _weekday_index(end_text)
            if start <= end:
                days.update(range(start, end + 1))
            else:
                days.update(range(start, 7))
                days.update(range(0, end + 1))
        else:
            days.add(_weekday_index(token))
    return frozenset(days)


def _weekday_index(text: str) -> int:
    lowered = text.strip().lower()
    if lowered in WEEKDAY_INDEX:
        return WEEKDAY_INDEX[lowered]
    try:
        number = int(lowered)
    except ValueError as exc:
        raise ValueError(
            f"cannot parse weekday {text!r}; use mon..sun or 0..6"
        ) from exc
    if not 0 <= number <= 6:
        raise ValueError("weekday numbers must be 0..6")
    return number


def parse_time_window(value: Optional[str]) -> Tuple[int, int]:
    """Parse ``07:00-18:00`` into minute offsets."""

    if not value or not str(value).strip():
        return 0, 24 * 60

    text = str(value).strip()
    if "-" not in text:
        raise ValueError("--time-window must look like HH:MM-HH:MM")
    start_text, end_text = text.split("-", 1)
    start = _minute_of_day(start_text)
    end = _minute_of_day(end_text)
    if start == end:
        raise ValueError("--time-window start and end must differ")
    return start, end


def _minute_of_day(text: str) -> int:
    parts = text.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"cannot parse time {text!r}; use HH:MM")
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError as exc:
        raise ValueError(f"cannot parse time {text!r}; use HH:MM") from exc
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"time out of range: {text!r}")
    return hour * 60 + minute


def build_window(
    weekdays: Optional[str] = None,
    time_window: Optional[str] = None,
) -> SessionWindow:
    start, end = parse_time_window(time_window)
    return SessionWindow(
        weekdays=parse_weekdays(weekdays),
        start_minute=start,
        end_minute=end,
    )


def resolve_range(
    *,
    start: Optional[str] = None,
    end: Optional[str] = None,
    hours: Optional[float] = None,
    days: Optional[float] = None,
    max_days: float = DEFAULT_MAX_DAYS,
    now: Optional[int] = None,
) -> Tuple[int, int]:
    """Resolve a UTC start/end range.

    ``--days`` and ``--hours`` are relative to now and take precedence over an
    explicit ``--start``. ``end`` defaults to now and is clamped to now.
    """

    current = int(now if now is not None else now_ts())
    if days is not None and hours is not None:
        raise ValueError("use either --days or --hours, not both")
    if days is not None:
        if days <= 0:
            raise ValueError("--days must be positive")
        end_ts = current
        start_ts = current - int(round(float(days) * 86400))
    elif hours is not None:
        if hours <= 0:
            raise ValueError("--hours must be positive")
        end_ts = current
        start_ts = current - int(round(float(hours) * 3600))
    else:
        if not start:
            raise ValueError("provide --start or --days/--hours")
        start_ts = parse_timestamp(start)
        end_ts = parse_timestamp(end) if end else current

    if end_ts > current:
        end_ts = current
    if start_ts >= end_ts:
        raise ValueError("start must be before end")
    if (end_ts - start_ts) > max_days * 86400:
        raise ValueError(
            f"range exceeds the {max_days:g}-day limit; "
            "fetch in smaller chunks or raise --max-days"
        )
    return start_ts, end_ts


def iter_chunks(start: int, end: int, chunk_seconds: int) -> Iterator[Tuple[int, int]]:
    """Yield ``(chunk_start, chunk_end)`` windows covering ``[start, end)``."""

    if chunk_seconds <= 0:
        raise ValueError("chunk_seconds must be positive")
    cursor = int(start)
    while cursor < end:
        chunk_end = min(cursor + chunk_seconds, end)
        yield cursor, chunk_end
        cursor = chunk_end


def plan_chunks(
    start: int,
    end: int,
    *,
    window: SessionWindow,
    chunk_seconds: int = 86400,
) -> list[Tuple[int, int]]:
    """Return only the chunks that overlap the session window."""

    selected: list[Tuple[int, int]] = []
    for chunk_start, chunk_end in iter_chunks(start, end, chunk_seconds):
        probe = chunk_start
        while probe < chunk_end:
            if window.allows(probe):
                selected.append((chunk_start, chunk_end))
                break
            probe += 900
    return selected


def window_for_day(timestamp: int) -> Tuple[int, int]:
    """Return the UTC midnight boundaries around a timestamp."""

    day = datetime.fromtimestamp(int(timestamp), tz=timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    start = int(day.timestamp())
    return start, start + 86400


def next_day(timestamp: int) -> int:
    start, _ = window_for_day(timestamp)
    return start + 86400


def weekday_name(timestamp: int) -> str:
    moment = datetime.fromtimestamp(int(timestamp), tz=timezone.utc)
    return WEEKDAY_NAMES[moment.weekday()]


__all__ = [
    "DEFAULT_MAX_DAYS",
    "SessionWindow",
    "build_window",
    "format_duration",
    "format_filename",
    "format_utc",
    "iter_chunks",
    "next_day",
    "now_ts",
    "parse_timestamp",
    "parse_time_window",
    "parse_weekdays",
    "plan_chunks",
    "resolve_range",
    "weekday_name",
    "window_for_day",
]
