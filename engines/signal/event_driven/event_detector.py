"""C8 auction event detection against the C5-C7 key prices.

Five events are detected: edge probe, edge re-entry, centre touch, extreme
sweep and macro extreme test. Each record keeps the direction of the cross so
the decision engine can score rotation and continuation readings.

Debounce: one evaluation per event, level and direction inside a forming
candle. A key is re-armed only after price moves ``retrigger_band_atr`` away
from the level, which stops the flip-flopping around POC_3.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, List, Mapping, Optional, Tuple

from .feature_schema import EVENT_LEVELS, EventSnapshot
from .features import FeatureInput, FeatureResult, build_event_snapshot


@dataclass(frozen=True)
class EventDetectorConfig:
    """Arrival and re-trigger bands in ATR_7."""

    arrival_band_atr: float = 0.08
    retrigger_band_atr: float = 0.25

    def __post_init__(self) -> None:
        for name in ("arrival_band_atr", "retrigger_band_atr"):
            value = getattr(self, name)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value < 0
            ):
                raise ValueError(f"{name} must be finite and non-negative")

    @classmethod
    def from_mapping(cls, config: Mapping[str, object]) -> "EventDetectorConfig":
        unknown = set(config) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError(f"Unknown event detector settings: {sorted(unknown)}")
        return cls(**dict(config))


class EventDetector:
    """Detect auction events for one event-time snapshot."""

    def __init__(self, config: Optional[EventDetectorConfig] = None) -> None:
        self.config = config or EventDetectorConfig()
        self._forming_open_timestamp: Optional[float] = None
        self._fired: Dict[Tuple[int, str, int], float] = {}

    def detect(
        self,
        asset: str,
        source: FeatureInput,
        result: FeatureResult,
    ) -> List[EventSnapshot]:
        if result.event_timestamp != source.event_timestamp:
            raise ValueError("Feature result timestamp does not match its input")
        if result.event_price != source.forming_ticks[-1].price:
            raise ValueError("Feature result price does not match the latest tick")
        if not asset:
            raise ValueError("Asset must not be empty")
        self._reset_for_new_candle(source.forming_open_timestamp)

        levels = result.levels
        price = result.event_price
        previous_price = (
            source.forming_ticks[-2].price
            if len(source.forming_ticks) > 1
            else source.forming_open_price
        )
        atr7 = float(levels.get("atr_7", 0.0) or 0.0)
        if atr7 <= 0:
            raise ValueError("Feature result must contain a positive ATR_7")
        self._rearm(price, atr7)

        def available(event_id: int) -> bool:
            return all(name in levels for name in EVENT_LEVELS[event_id])

        def cross(name: str) -> int:
            level = levels.get(name)
            if level is None:
                return 0
            return _cross_direction(previous_price, price, float(level))

        matches: List[Tuple[int, str, int]] = []

        if available(1):
            if cross("vah_3") == 1:
                matches.append((1, "vah_3", 1))
            if cross("val_3") == -1:
                matches.append((1, "val_3", -1))

        if available(2):
            if cross("vah_3") == -1:
                matches.append((2, "vah_3", -1))
            if cross("val_3") == 1:
                matches.append((2, "val_3", 1))

        if available(3):
            band = self.config.arrival_band_atr * atr7
            focus = float(levels["poc_3"])
            previous_distance = abs(previous_price - focus)
            current_distance = abs(price - focus)
            if current_distance <= band < previous_distance:
                direction = 1 if price > previous_price else -1 if price < previous_price else 0
                if direction:
                    matches.append((3, "poc_3", direction))

        if available(4):
            if cross("high_3") == 1:
                matches.append((4, "high_3", 1))
            if cross("low_3") == -1:
                matches.append((4, "low_3", -1))

        if available(5):
            if cross("high_7") == 1:
                matches.append((5, "high_7", 1))
            if cross("low_7") == -1:
                matches.append((5, "low_7", -1))

        events: List[EventSnapshot] = []
        for event_id, level_name, direction in matches:
            key = (event_id, level_name, direction)
            level_price = float(levels[level_name])
            if key in self._fired:
                continue
            self._fired[key] = level_price
            events.append(
                build_event_snapshot(
                    asset=asset,
                    source=source,
                    result=result,
                    event_id=event_id,
                    event_direction=direction,
                    trigger_level=level_name,
                    event_timestamp=source.event_timestamp,
                )
            )
        return events

    def _rearm(self, price: float, atr7: float) -> None:
        band = self.config.retrigger_band_atr * atr7
        if not self._fired:
            return
        released = [
            key
            for key, level_price in self._fired.items()
            if abs(price - level_price) > band
        ]
        for key in released:
            del self._fired[key]

    def _reset_for_new_candle(self, open_timestamp: float) -> None:
        if self._forming_open_timestamp != open_timestamp:
            self._forming_open_timestamp = open_timestamp
            self._fired.clear()


def _cross_direction(previous: float, current: float, level: float) -> int:
    if previous < level <= current:
        return 1
    if previous > level >= current:
        return -1
    return 0


__all__ = ["EventDetector", "EventDetectorConfig"]
