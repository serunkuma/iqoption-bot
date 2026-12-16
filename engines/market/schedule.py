"""Weekly market-hours schedule for an asset.

Times in the config are local wall-clock times for the asset, with an explicit
fixed UTC offset (``timezone_offset_hours``). The runner converts event times
to that offset and uses two rules:

* ``is_open`` — whether the market is currently inside a weekly window;
* ``entry_allowed`` — open and at least ``entry_buffer_seconds`` before the
  close, so a 60-second contract never spans a market break.

The watchdog uses ``is_open`` to idle during a scheduled break instead of
reporting the quiet feed as stalled. A closed day (empty list) is allowed.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional, Tuple

_WEEKDAYS = {
    "mon": 0,
    "monday": 0,
    "tue": 1,
    "tuesday": 1,
    "wed": 2,
    "wednesday": 2,
    "thu": 3,
    "thursday": 3,
    "fri": 4,
    "friday": 4,
    "sat": 5,
    "saturday": 5,
    "sun": 6,
    "sunday": 6,
}
_SECONDS_PER_DAY = 24 * 60 * 60


def _parse_clock(value: Any, label: str, *, end: bool = False) -> int:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a HH:MM string")
    text = value.strip()
    parts = text.split(":")
    if len(parts) != 2:
        raise ValueError(f"{label} must be HH:MM; got {value!r}")
    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except ValueError as exc:
        raise ValueError(f"{label} must be HH:MM; got {value!r}") from exc
    if not 0 <= hour <= 24 or not 0 <= minute <= 59:
        raise ValueError(f"{label} out of range: {value!r}")
    if hour == 24 and minute != 0:
        raise ValueError(f"{label} out of range: {value!r}")
    if end and hour == 23 and minute == 59:
        # "23:59" in a broker schedule means through the end of the day.
        return _SECONDS_PER_DAY
    return hour * 3600 + minute * 60


@dataclass(frozen=True)
class TradingSchedule:
    offset_minutes: int
    #: 0=Monday .. 6=Sunday; each day is sorted (start, end) seconds local.
    weekly: Tuple[Tuple[Tuple[int, int], ...], ...]
    entry_buffer_seconds: float = 60.0

    def __post_init__(self) -> None:
        if len(self.weekly) != 7:
            raise ValueError("schedule weekly must contain seven days")
        if not -14 * 60 <= int(self.offset_minutes) <= 14 * 60:
            raise ValueError("schedule timezone_offset_hours is out of range")
        if float(self.entry_buffer_seconds) < 0:
            raise ValueError("schedule entry_buffer_seconds must be non-negative")
        for index, intervals in enumerate(self.weekly):
            previous_end = -1
            for start, end in intervals:
                if not 0 <= start < end <= _SECONDS_PER_DAY:
                    raise ValueError(
                        f"schedule day {index} has an invalid interval {start}-{end}"
                    )
                if start < previous_end:
                    raise ValueError(f"schedule day {index} intervals overlap")
                previous_end = end

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "TradingSchedule":
        if not isinstance(raw, Mapping):
            raise ValueError("schedule must be a mapping")
        allowed = {"timezone_offset_hours", "weekly", "entry_buffer_seconds"}
        unknown = set(raw) - allowed
        if unknown:
            raise ValueError(f"unknown schedule keys: {sorted(unknown)}")
        offset_hours = float(raw.get("timezone_offset_hours", 0.0))
        offset_minutes = int(round(offset_hours * 60))
        buffer_raw = raw.get("entry_buffer_seconds", 60.0)
        entry_buffer = float(buffer_raw)
        weekly_raw = raw.get("weekly", {})
        if not isinstance(weekly_raw, Mapping):
            raise ValueError("schedule weekly must be a mapping")
        days: list[list[Tuple[int, int]]] = [[] for _ in range(7)]
        for key, windows in weekly_raw.items():
            day = _WEEKDAYS.get(str(key).strip().lower())
            if day is None:
                raise ValueError(f"unknown schedule weekday: {key!r}")
            if windows is None:
                continue
            if not isinstance(windows, (list, tuple)):
                raise ValueError(f"schedule {key} must be a list of [start, end]")
            parsed: list[Tuple[int, int]] = []
            for interval in windows:
                if (
                    not isinstance(interval, (list, tuple))
                    or len(interval) != 2
                ):
                    raise ValueError(
                        f"schedule {key} interval must be [start, end]; got {interval!r}"
                    )
                start = _parse_clock(interval[0], f"{key} start")
                end = _parse_clock(interval[1], f"{key} end", end=True)
                if start >= end:
                    raise ValueError(
                        f"schedule {key} interval must end after it starts: {interval!r}"
                    )
                parsed.append((start, end))
            parsed.sort()
            days[day] = parsed
        return cls(
            offset_minutes=offset_minutes,
            weekly=tuple(tuple(day) for day in days),
            entry_buffer_seconds=entry_buffer,
        )

    def _local(self, timestamp: float) -> datetime:
        zone = timezone(timedelta(minutes=int(self.offset_minutes)))
        return datetime.fromtimestamp(float(timestamp), tz=zone)

    def _interval_at(
        self, timestamp: float
    ) -> Optional[Tuple[int, int, int, int]]:
        local = self._local(timestamp)
        seconds = local.hour * 3600 + local.minute * 60 + local.second
        for start, end in self.weekly[local.weekday()]:
            if start <= seconds < end:
                return local.weekday(), start, end, seconds
        return None

    def is_open(self, timestamp: float) -> bool:
        return self._interval_at(timestamp) is not None

    def is_open_between(self, start: float, end: float) -> bool:
        """Whether any part of the UTC interval [start, end) is scheduled open."""
        if float(end) <= float(start):
            return False
        offset = int(self.offset_minutes) * 60
        first_day = int((float(start) + offset) // 86400)
        last_day = int((float(end) - 1e-9 + offset) // 86400)
        for day_number in range(first_day, last_day + 1):
            weekday = datetime.fromtimestamp(
                day_number * 86400, tz=timezone.utc
            ).weekday()
            base = day_number * 86400 - offset
            for window_start, window_end in self.weekly[weekday]:
                if base + window_start < end and base + window_end > start:
                    return True
        return False

    def seconds_to_close(self, timestamp: float) -> Optional[float]:
        found = self._interval_at(timestamp)
        if found is None:
            return None
        return float(found[2] - found[3])

    def seconds_since_open(self, timestamp: float) -> Optional[float]:
        found = self._interval_at(timestamp)
        if found is None:
            return None
        return float(found[3] - found[1])

    def entry_allowed(
        self,
        timestamp: float,
        *,
        buffer_seconds: Optional[float] = None,
    ) -> bool:
        if not self.is_open(timestamp):
            return False
        buffer = (
            float(self.entry_buffer_seconds)
            if buffer_seconds is None
            else float(buffer_seconds)
        )
        remaining = self.seconds_to_close(timestamp)
        return remaining is not None and remaining >= buffer

    def describe(self) -> str:
        sign = "+" if self.offset_minutes >= 0 else "-"
        hours, minutes = divmod(abs(int(self.offset_minutes)), 60)
        return f"UTC{sign}{hours:02d}:{minutes:02d} weekly"


__all__ = ["TradingSchedule"]
