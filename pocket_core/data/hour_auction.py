"""One-hour auction gauge built from completed one-minute candles.

The gauge answers two questions the event engine needs as context:

* Which side has controlled the last hour, and how surely?
* How often does the auction rotate, and are its value edges defended?

Everything here is a count, a duration or a rate. No price levels are compared
in the feature vector; the value edges are only used to count defence tests.

Control values need ``min_control_minutes`` completed candles. Edge values need
``edge_minutes`` candles that carry real tick distributions, because the value
area comes from a 70% tick profile.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, Optional, Sequence, Tuple

from pocket_core.data.candles import CandleSnapshot
from pocket_core.data.shared_features import VALUE_AREA_FRACTION, build_profile

HOUR_WINDOW_MINUTES = 60
MIN_CONTROL_MINUTES = 30
EDGE_MINUTES = 60


@dataclass(frozen=True)
class HourAuction:
    """Rolling one-hour auction statistics."""

    window_minutes: int = 0
    control_z: float = 0.0
    spell_minutes: float = 0.0
    rotations_per_hour: float = 0.0
    efficiency: float = 0.0
    edge_hold_above: Optional[float] = None
    edge_hold_below: Optional[float] = None
    edge_visits_above: int = 0
    edge_visits_below: int = 0
    control_ready: bool = False
    edges_ready: bool = False

    def __post_init__(self) -> None:
        for name in (
            "control_z",
            "spell_minutes",
            "rotations_per_hour",
            "efficiency",
        ):
            if not math.isfinite(float(getattr(self, name))):
                raise ValueError(f"Hour auction {name} must be finite")
        for name in ("edge_hold_above", "edge_hold_below"):
            value = getattr(self, name)
            if value is not None and (
                not math.isfinite(float(value)) or not 0.0 <= float(value) <= 1.0
            ):
                raise ValueError(f"Hour auction {name} must be None or in [0, 1]")
        if self.edge_visits_above < 0 or self.edge_visits_below < 0:
            raise ValueError("Hour auction edge visit counts must not be negative")
        if self.window_minutes < 0:
            raise ValueError("Hour auction window minutes must not be negative")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "window_minutes": self.window_minutes,
            "control_z": self.control_z,
            "spell_minutes": self.spell_minutes,
            "rotations_per_hour": self.rotations_per_hour,
            "efficiency": self.efficiency,
            "edge_hold_above": self.edge_hold_above,
            "edge_hold_below": self.edge_hold_below,
            "edge_visits_above": self.edge_visits_above,
            "edge_visits_below": self.edge_visits_below,
            "control_ready": self.control_ready,
            "edges_ready": self.edges_ready,
        }


EMPTY_HOUR_AUCTION = HourAuction()


class HourAuctionBuilder:
    """Build the gauge from the trailing hour of completed candles."""

    def __init__(
        self,
        *,
        min_control_minutes: int = MIN_CONTROL_MINUTES,
        edge_minutes: int = EDGE_MINUTES,
        value_area_fraction: float = VALUE_AREA_FRACTION,
    ) -> None:
        if min_control_minutes < 1:
            raise ValueError("min_control_minutes must be positive")
        if edge_minutes < 1:
            raise ValueError("edge_minutes must be positive")
        if not 0.0 < value_area_fraction <= 1.0:
            raise ValueError("value_area_fraction must be in (0, 1]")
        self._min_control_minutes = int(min_control_minutes)
        self._edge_minutes = int(edge_minutes)
        self._value_area_fraction = float(value_area_fraction)

    def build(
        self,
        candles: Sequence[CandleSnapshot],
        atr_7: float,
        min_tick_size: float,
    ) -> HourAuction:
        window = tuple(candles)[-HOUR_WINDOW_MINUTES:]
        if not window:
            return EMPTY_HOUR_AUCTION

        control = self._control(window)
        edges = self._edges(window, atr_7, min_tick_size)
        return HourAuction(
            window_minutes=len(window),
            control_z=control["control_z"],
            spell_minutes=control["spell_minutes"],
            rotations_per_hour=control["rotations_per_hour"],
            efficiency=control["efficiency"],
            control_ready=control["ready"],
            **edges,
        )

    def _control(self, window: Tuple[CandleSnapshot, ...]) -> Dict[str, float]:
        directions = [
            1 if candle.close > candle.open else -1 if candle.close < candle.open else 0
            for candle in window
        ]
        decisive = [value for value in directions if value]
        ready = len(window) >= self._min_control_minutes and bool(decisive)
        if not ready:
            return {
                "control_z": 0.0,
                "spell_minutes": 0.0,
                "rotations_per_hour": 0.0,
                "efficiency": 0.0,
                "ready": False,
            }

        bulls = sum(1 for value in decisive if value > 0)
        bears = sum(1 for value in decisive if value < 0)
        control_z = (bulls - bears) / math.sqrt(len(decisive))

        spell = 0
        for value in reversed(decisive):
            if value == decisive[-1]:
                spell += value
            else:
                break

        switches = sum(
            1
            for previous, current in zip(decisive, decisive[1:])
            if previous != current
        )
        rotations_per_hour = switches / len(window) * 60.0

        body_sum = sum(abs(candle.close - candle.open) for candle in window)
        net_move = abs(window[-1].close - window[0].open)
        efficiency = net_move / body_sum if body_sum > 0 else 0.0

        return {
            "control_z": control_z,
            "spell_minutes": float(spell),
            "rotations_per_hour": rotations_per_hour,
            "efficiency": efficiency,
            "ready": True,
        }

    def _edges(
        self,
        window: Tuple[CandleSnapshot, ...],
        atr_7: float,
        min_tick_size: float,
    ) -> Dict[str, Any]:
        covered = [candle for candle in window if candle.ticks]
        if len(covered) < self._edge_minutes or len(window) < 2:
            return {
                "edge_hold_above": None,
                "edge_hold_below": None,
                "edge_visits_above": 0,
                "edge_visits_below": 0,
                "edges_ready": False,
            }

        bin_size = max(float(atr_7) / 20.0, float(min_tick_size))
        try:
            profile = build_profile(
                tuple(tick for candle in window for tick in candle.ticks),
                bin_size,
            )
        except ValueError:
            return {
                "edge_hold_above": None,
                "edge_hold_below": None,
                "edge_visits_above": 0,
                "edge_visits_below": 0,
                "edges_ready": False,
            }
        if profile.vah <= profile.val:
            return {
                "edge_hold_above": None,
                "edge_hold_below": None,
                "edge_visits_above": 0,
                "edge_visits_below": 0,
                "edges_ready": False,
            }

        visits_above = 0
        held_above = 0
        visits_below = 0
        held_below = 0
        for current, following in zip(window, window[1:]):
            if current.close > profile.vah:
                visits_above += 1
                if following.close <= profile.vah:
                    held_above += 1
            elif current.close < profile.val:
                visits_below += 1
                if following.close >= profile.val:
                    held_below += 1

        return {
            "edge_hold_above": (held_above / visits_above) if visits_above else None,
            "edge_hold_below": (held_below / visits_below) if visits_below else None,
            "edge_visits_above": visits_above,
            "edge_visits_below": visits_below,
            "edges_ready": True,
        }


__all__ = [
    "EDGE_MINUTES",
    "EMPTY_HOUR_AUCTION",
    "HOUR_WINDOW_MINUTES",
    "HourAuction",
    "HourAuctionBuilder",
    "MIN_CONTROL_MINUTES",
]
