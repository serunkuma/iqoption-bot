"""Shared location geometry for the event directional and filter models.

The 27-value event schema already carries several distances, but it does not
carry the trigger-relative extension or the 7-candle extremes. This module
computes those values once so training, serving and online refits stay aligned.
"""

from __future__ import annotations

import math
from typing import Mapping, Optional

TRIGGER_LEVEL_CODES: Mapping[str, int] = {
    "vah_3": 1,
    "val_3": 2,
    "poc_3": 3,
    "high_3": 4,
    "low_3": 5,
    "high_7": 6,
    "low_7": 7,
}

READING_CODES: Mapping[str, int] = {
    "rotation": 0,
    "continuation": 1,
}

FILTER_LOCATION_FEATURES = (
    "loc_zone_3",
    "loc_dist_vah_atr",
    "loc_dist_val_atr",
    "loc_dist_high3_atr",
    "loc_dist_low3_atr",
    "loc_dist_high7_atr",
    "loc_dist_low7_atr",
    "loc_dist_poc_atr",
    "loc_outside_value_atr",
    "loc_breakout_extension_atr",
    "loc_event_id",
    "loc_event_direction",
    "loc_reading_code",
    "loc_side_code",
    "loc_trigger_level_code",
    "loc_extension_x_cont",
    "loc_side_x_zone",
)

DIRECTION_LOCATION_FEATURES = (
    "dir_breakout_extension_atr",
    "dir_dist_vah_atr",
    "dir_dist_val_atr",
    "dir_dist_high3_atr",
    "dir_dist_low3_atr",
    "dir_dist_high7_atr",
    "dir_dist_low7_atr",
    "dir_dist_poc_atr",
    "dir_zone_3",
    "dir_event_id",
    "dir_event_direction",
    "dir_reading_code",
    "dir_side_code",
    "dir_trigger_level_code",
)

CONTEXT_FEATURE_NAMES = (
    "ctx_hour_sin",
    "ctx_hour_cos",
    "ctx_roc8_clip",
    "ctx_roc7_clip",
    "ctx_roc3_clip",
    "ctx_accel8_clip",
)

FILTER_LOCATION_FEATURES = FILTER_LOCATION_FEATURES + CONTEXT_FEATURE_NAMES
DIRECTION_LOCATION_FEATURES = DIRECTION_LOCATION_FEATURES + CONTEXT_FEATURE_NAMES


def _level(levels: Mapping[str, float], name: str) -> Optional[float]:
    value = levels.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _atr(levels: Mapping[str, float]) -> float:
    return max(_level(levels, "atr_7") or 0.0, 1e-12)


def _zone(price: float, levels: Mapping[str, float]) -> float:
    low = _level(levels, "low_3")
    val = _level(levels, "val_3")
    poc = _level(levels, "poc_3")
    vah = _level(levels, "vah_3")
    high = _level(levels, "high_3")
    if None in (low, val, poc, vah, high):
        return 0.0
    if price < low:
        return 1.0
    if price < val:
        return 2.0
    if price < poc:
        return 3.0
    if price < vah:
        return 4.0
    if price <= high:
        return 5.0
    return 6.0


def _outside_value(price: float, levels: Mapping[str, float]) -> float:
    vah = _level(levels, "vah_3")
    val = _level(levels, "val_3")
    if vah is None or val is None:
        return 0.0
    if price > vah:
        return price - vah
    if price < val:
        return price - val
    return 0.0


def _distance(price: float, levels: Mapping[str, float], name: str, atr: float) -> float:
    level = _level(levels, name)
    return (price - level) / atr if level is not None else 0.0


def trigger_extension_atr(
    price: float,
    levels: Mapping[str, float],
    event_direction: int,
    trigger_level: str,
) -> float:
    """Signed distance beyond the trigger level in the event direction."""

    level = _level(levels, trigger_level)
    if level is None:
        return 0.0
    return (float(price) - level) * float(event_direction) / _atr(levels)


def _clip(value: float, low: float, high: float) -> float:
    return max(low, min(high, float(value)))


def _context_values(
    timestamp: float, features: Mapping[str, float]
) -> dict[str, float]:
    hour = (float(timestamp) % 86400.0) / 3600.0
    angle = 2.0 * math.pi * hour / 24.0
    return {
        "ctx_hour_sin": math.sin(angle),
        "ctx_hour_cos": math.cos(angle),
        "ctx_roc8_clip": _clip(features.get("roc_8", 0.0) or 0.0, -5.0, 5.0),
        "ctx_roc7_clip": _clip(features.get("roc_7", 0.0) or 0.0, -5.0, 5.0),
        "ctx_roc3_clip": _clip(features.get("roc_3", 0.0) or 0.0, -5.0, 5.0),
        "ctx_accel8_clip": _clip(
            features.get("accel_8", 0.0) or 0.0, -5.0, 5.0
        ),
    }


def filter_location_values(
    *,
    event_features: Mapping[str, float],
    levels: Mapping[str, float],
    price: float,
    event_id: int,
    event_direction: int,
    trigger_level: str,
    reading: str,
    side: int,
    timestamp: float = 0.0,
) -> dict[str, float]:
    """Location block appended to the filter feature vector."""

    atr = _atr(levels)
    zone = float(event_features.get("zone_3", _zone(float(price), levels)) or 0.0)
    extension = trigger_extension_atr(price, levels, event_direction, trigger_level)
    outside = event_features.get("outside_value_3_atr")
    if outside is None:
        outside = _outside_value(float(price), levels) / atr
    return {
        "loc_zone_3": zone,
        "loc_dist_vah_atr": _distance(float(price), levels, "vah_3", atr),
        "loc_dist_val_atr": _distance(float(price), levels, "val_3", atr),
        "loc_dist_high3_atr": _distance(float(price), levels, "high_3", atr),
        "loc_dist_low3_atr": _distance(float(price), levels, "low_3", atr),
        "loc_dist_high7_atr": _distance(float(price), levels, "high_7", atr),
        "loc_dist_low7_atr": _distance(float(price), levels, "low_7", atr),
        "loc_dist_poc_atr": _distance(float(price), levels, "poc_3", atr),
        "loc_outside_value_atr": float(outside or 0.0),
        "loc_breakout_extension_atr": extension,
        "loc_event_id": float(event_id),
        "loc_event_direction": float(event_direction),
        "loc_reading_code": float(READING_CODES.get(reading, 0)),
        "loc_side_code": float(side),
        "loc_trigger_level_code": float(TRIGGER_LEVEL_CODES.get(trigger_level, 0)),
        "loc_extension_x_cont": extension if reading == "continuation" else 0.0,
        "loc_side_x_zone": float(side) * zone,
        **_context_values(timestamp, event_features),
    }


def direction_location_values(
    *,
    features: Mapping[str, float],
    levels: Mapping[str, float],
    price: float,
    event_id: int,
    event_direction: int,
    trigger_level: str,
    timestamp: float = 0.0,
    reading: str = "rotation",
    side: int = 1,
) -> dict[str, float]:
    """Location block appended to the directional candidate vector."""

    atr = _atr(levels)
    return {
        "dir_breakout_extension_atr": trigger_extension_atr(
            price, levels, event_direction, trigger_level
        ),
        "dir_dist_vah_atr": _distance(float(price), levels, "vah_3", atr),
        "dir_dist_val_atr": _distance(float(price), levels, "val_3", atr),
        "dir_dist_high3_atr": _distance(float(price), levels, "high_3", atr),
        "dir_dist_low3_atr": _distance(float(price), levels, "low_3", atr),
        "dir_dist_high7_atr": _distance(float(price), levels, "high_7", atr),
        "dir_dist_low7_atr": _distance(float(price), levels, "low_7", atr),
        "dir_dist_poc_atr": _distance(float(price), levels, "poc_3", atr),
        "dir_zone_3": float(features.get("zone_3", _zone(float(price), levels)) or 0.0),
        "dir_event_id": float(event_id),
        "dir_event_direction": float(event_direction),
        "dir_reading_code": float(READING_CODES.get(reading, 0)),
        "dir_side_code": float(side),
        "dir_trigger_level_code": float(TRIGGER_LEVEL_CODES.get(trigger_level, 0)),
        **_context_values(timestamp, features),
    }


__all__ = [
    "DIRECTION_LOCATION_FEATURES",
    "FILTER_LOCATION_FEATURES",
    "READING_CODES",
    "TRIGGER_LEVEL_CODES",
    "direction_location_values",
    "filter_location_values",
    "trigger_extension_atr",
]
