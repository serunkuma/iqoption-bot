"""Time windows: turn friendly phrases into UTC ranges.

``--from yesterday``, ``--from "last weekend"``, ``--last 12h`` and
``--from asia`` all resolve here, so every command agrees about what a window
means. Everything is UTC; local time is only ever used for display.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

UTC = timezone.utc

WEEKDAYS = {
    "mon": 0, "monday": 0,
    "tue": 1, "tuesday": 1,
    "wed": 2, "wednesday": 2,
    "thu": 3, "thursday": 3,
    "fri": 4, "friday": 4,
    "sat": 5, "saturday": 5,
    "sun": 6, "sunday": 6,
}

#: Trading sessions, in UTC hours. Overlaps are real and intentional.
SESSIONS = {
    "asia": (0, 9),
    "london": (7, 16),
    "newyork": (13, 22),
    "ny": (13, 22),
}

#: Most recent Friday 22:00 UTC, treated as the weekend boundary.
FRIDAY_CLOSE_HOUR = 22

DURATION = re.compile(r"^(\d+(?:\.\d+)?)\s*([smhdw])$")
DURATION_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def format_utc(timestamp: int) -> str:
    return datetime.fromtimestamp(int(timestamp), tz=UTC).strftime("%Y-%m-%d %H:%M:%S")


def format_local(timestamp: int) -> str:
    return datetime.fromtimestamp(int(timestamp)).strftime("%Y-%m-%d %H:%M:%S")


def format_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def parse_duration(text: str) -> int:
    match = DURATION.match(str(text).strip().lower())
    if not match:
        raise ValueError(
            f"cannot read duration {text!r}; use forms like 90m, 12h, 2d, 1w"
        )
    value, unit = match.groups()
    return int(float(value) * DURATION_UNITS[unit])


def _day_start(timestamp: int) -> int:
    moment = datetime.fromtimestamp(int(timestamp), tz=UTC)
    return int(moment.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())


def _most_recent_weekday(now: int, weekday: int, hour: int = 0) -> int:
    """Most recent occurrence of ``weekday`` at ``hour`` UTC, never in the future."""

    start = _day_start(now)
    delta = (datetime.fromtimestamp(start, tz=UTC).weekday() - weekday) % 7
    candidate = start - delta * 86400 + hour * 3600
    if candidate > now:
        candidate -= 7 * 86400
    return candidate


def _recent_session(start_hour: int, end_hour: int, now: int) -> Tuple[int, int]:
    """Most recent occurrence of a daily session, end clamped to ``now``."""

    start = _day_start(now) + start_hour * 3600
    if now < start:
        start -= 86400
    length = (end_hour - start_hour) % 24 or 24
    end = min(start + length * 3600, now)
    return start, end


def resolve_instant(text: str, now: int) -> int:
    """Resolve a name, ISO date/time, epoch value, or duration into epoch seconds."""

    raw = str(text).strip()
    if not raw:
        raise ValueError("empty time value")
    lowered = raw.lower()

    if lowered == "now":
        return now
    if lowered == "today":
        return _day_start(now)
    if lowered == "yesterday":
        return _day_start(now) - 86400
    if lowered in ("friday-close", "market-close", "close"):
        return _most_recent_weekday(now, 4, FRIDAY_CLOSE_HOUR)
    if lowered in WEEKDAYS:
        return _most_recent_weekday(now, WEEKDAYS[lowered])

    if DURATION.match(lowered):
        return now - parse_duration(lowered)

    if raw.isdigit():
        return int(raw)

    normalized = raw.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(
            f"cannot read time {text!r}; use a date, a date-time, an epoch value, "
            "or a name such as now, yesterday, friday-close, or 12h"
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return int(parsed.timestamp())


def resolve_window(text: str, now: int) -> Tuple[int, int]:
    """Resolve a named window into ``(start, end)``, end clamped to ``now``."""

    lowered = str(text).strip().lower()

    if lowered in ("weekend", "last weekend", "the weekend"):
        start = _most_recent_weekday(now, 5)  # Saturday 00:00
        return start, min(start + 2 * 86400, now)

    if lowered in ("week", "this week", "last week"):
        start = _most_recent_weekday(now, 0)  # Monday 00:00
        return start, now

    if lowered in ("today", "yesterday"):
        start = _day_start(now) if lowered == "today" else _day_start(now) - 86400
        return start, min(start + 86400, now)

    if lowered in SESSIONS:
        return _recent_session(*SESSIONS[lowered], now)

    if DURATION.match(lowered):
        return now - parse_duration(lowered), now

    raise ValueError(
        f"cannot read window {text!r}; use weekend, today, yesterday, week, "
        "asia, london, newyork, or a duration such as 12h"
    )


def resolve_range(
    *,
    from_text: Optional[str] = None,
    to_text: Optional[str] = None,
    last_text: Optional[str] = None,
    now: Optional[int] = None,
) -> Tuple[int, int]:
    """Resolve the harvest window from CLI values.

    With no values the caller gets ``(None, None)``-equivalent behaviour by
    passing ``None``; this function always returns a concrete range.
    """

    current = int(now if now is not None else datetime.now(UTC).timestamp())

    if last_text:
        if from_text or to_text:
            raise ValueError("use --last on its own, or --from/--to")
        return current - parse_duration(last_text), current

    start: Optional[int] = None
    end: Optional[int] = None

    if from_text:
        # A window name contributes its start; the end stays "now" unless given.
        try:
            start, _window_end = resolve_window(from_text, current)
        except ValueError:
            start = resolve_instant(from_text, current)

    if to_text:
        # A window name contributes its end.
        try:
            _window_start, end = resolve_window(to_text, current)
        except ValueError:
            end = resolve_instant(to_text, current)

    if start is None:
        start = _day_start(current)

    if end is None:
        end = current

    if end > current:
        end = current
    if start >= end:
        raise ValueError(
            f"window start ({format_utc(start)}) must be before end ({format_utc(end)})"
        )
    return start, end


def describe_window(start: int, end: int) -> list[str]:
    """Two lines: UTC and local, so the window is never ambiguous."""

    return [
        f"window   : {format_utc(start)} -> {format_utc(end)} UTC",
        f"           {format_local(start)} -> {format_local(end)} local",
        f"requested: {format_duration(end - start)}",
    ]


def utc_date(timestamp: int) -> str:
    return datetime.fromtimestamp(int(timestamp), tz=UTC).strftime("%Y-%m-%d")


def format_filename(timestamp: int) -> str:
    return datetime.fromtimestamp(int(timestamp), tz=UTC).strftime("%Y%m%dT%H%M%SZ")


def add_days(timestamp: int, days: int) -> int:
    return int((datetime.fromtimestamp(int(timestamp), tz=UTC) + timedelta(days=days)).timestamp())
