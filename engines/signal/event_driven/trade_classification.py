"""Deterministic reading classification for auction events.

A reading is chosen by the decision engine, not by detection. These helpers
translate the chosen reading and trade direction into the trade type the
physics gate and the reports consume, and pick each candidate's direction.
"""

from __future__ import annotations

import math
from typing import Mapping, Tuple

from .feature_schema import EVENT_TYPES, READINGS_BY_EVENT, TRADE_TYPE_BY_READING

CANDIDATE_POLICY_FULL = "full"
CANDIDATE_POLICY_EDGE_ROTATION = "edge_rotation"
CANDIDATE_POLICIES: Tuple[str, ...] = (
    CANDIDATE_POLICY_FULL,
    CANDIDATE_POLICY_EDGE_ROTATION,
)
EDGE_ROTATION_EVENT_IDS = frozenset({1, 4, 5})


def candidate_direction(
    reading: str,
    event_direction: int,
    price: float,
    poc_3: float,
) -> int:
    """Return +1 for CALL and -1 for PUT, or 0 when the side is undecidable."""
    if reading not in TRADE_TYPE_BY_READING:
        raise ValueError(f"Unknown reading: {reading!r}")
    if event_direction not in (-1, 1):
        raise ValueError("Event direction must be -1 or 1")
    if not math.isfinite(price) or not math.isfinite(poc_3):
        raise ValueError("Price and POC_3 must be finite")

    if reading == "continuation":
        return event_direction
    if price > poc_3:
        return -1
    if price < poc_3:
        return 1
    return -event_direction


def trade_type_for_reading(reading: str) -> str:
    try:
        return TRADE_TYPE_BY_READING[reading]
    except KeyError as exc:  # pragma: no cover - guarded by the schema
        raise ValueError(f"Unknown reading: {reading!r}") from exc


def candidate_readings(
    event_id: int,
    candidate_policy: str = CANDIDATE_POLICY_FULL,
    *,
    include_event2_continuation: bool = True,
) -> Tuple[str, ...]:
    """Return the readings the candidate policy allows for one event.

    ``full`` preserves the legacy matrix: every schema reading for every event.
    ``edge_rotation`` is the v3 universe: event 1/4/5 rotation only; events 2
    and 3 produce no candidates.  ``include_event2_continuation`` lets legacy
    v4 trained packages keep their original six-family universe while manual,
    playbook, and newly trained packages can use the expanded ten-family one.
    """
    if type(event_id) is not int or event_id not in EVENT_TYPES:
        raise ValueError(f"Unknown event id: {event_id}")
    if candidate_policy not in CANDIDATE_POLICIES:
        raise ValueError(f"Unknown candidate policy: {candidate_policy!r}")
    if candidate_policy == CANDIDATE_POLICY_EDGE_ROTATION:
        return ("rotation",) if event_id in EDGE_ROTATION_EVENT_IDS else ()
    readings = READINGS_BY_EVENT[event_id]
    if not include_event2_continuation and event_id == 2:
        readings = tuple(reading for reading in readings if reading != "continuation")
    return readings


def describe_event(event_id: int) -> str:
    try:
        return EVENT_TYPES[event_id]
    except KeyError as exc:  # pragma: no cover - guarded by the schema
        raise ValueError(f"Unknown event id: {event_id}") from exc


def levels_available(levels: Mapping[str, float], names: Tuple[str, ...]) -> bool:
    return all(name in levels for name in names)


__all__ = [
    "CANDIDATE_POLICIES",
    "CANDIDATE_POLICY_EDGE_ROTATION",
    "CANDIDATE_POLICY_FULL",
    "EDGE_ROTATION_EVENT_IDS",
    "candidate_direction",
    "candidate_readings",
    "describe_event",
    "levels_available",
    "trade_type_for_reading",
]
