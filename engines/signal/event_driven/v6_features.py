"""Causal V6 playbook/scorecard feature warehouse.

V6 features are extracted only from trigger-time causal candidate fields:
event geometry from ``model_features``, relative level distances, and the
trigger-time ``context_card`` (location, auction state, structure, volatility,
session, 5-tick path, 180s tick walk).

The extractor never reads broker outcomes, labels, future ticks, or trade
records, so offline dataset construction and live scoring can share the exact
same deterministic function.
"""

from __future__ import annotations

import math
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

V6_FEATURE_SCHEMA_VERSION = "v6.0.0"

V6_FEATURE_BLOCKS: Dict[str, Tuple[str, ...]] = {
    "identity": ("evt_", "arm_"),
    "event_geometry": ("evt_", "level_"),
    "auction_location": ("cc_location_", "cc_auction_", "cc_position_"),
    "structure": ("cc_structure_", "cc_breakout_", "cc_short_term_"),
    "volatility_session": (
        "cc_volatility_",
        "cc_session_",
        "cc_phase_",
        "cc_weekday_",
    ),
    "path_180s": ("cc_path_", "walk_"),
}

# Known categorical vocabularies from context-card schema 1.1.0.
POSITION_VALUES = ("above_value", "inside_value", "below_value", "at_level", "unclear")
AUCTION_LABELS = ("balance", "probe", "acceptance", "rejection", "trend", "unclear")
SHORT_TERM_VALUES = ("hh_hl", "lh_ll", "mixed", "unclear")
BREAKOUT_STATES = (
    "none",
    "breaking_up",
    "breaking_down",
    "failed_up",
    "failed_down",
    "unclear",
)
VOLATILITY_STATES = (
    "dead",
    "active",
    "expanding",
    "contracting",
    "stable",
    "unclear",
)
SESSION_PHASES = (
    "closed",
    "pre_close",
    "open",
    "first_hour",
    "midday",
    "close",
    "unknown",
)
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
WALK_TREND_LABELS = (
    "ranged",
    "sold_off_persistently",
    "drifted_lower",
    "sold_off",
    "rallied_persistently",
    "drifted_higher",
    "rallied",
    "unclear",
)
LEVEL_NAMES = ("poc_3", "vah_3", "val_3", "high_3", "low_3", "high_7", "low_7")

# Legacy v2-playbook outputs and context-card duplicates from the old
# ``model_features`` snapshot are owned by the explicit context extractor below
# (``cc_*`` / ``cc_path_*`` / ``walk_*``), so they are not copied a second time
# into the v6 warehouse.  In particular, old ``playbook_*`` decisions must never
# become inputs to the outcome-derived v3 scorecard.
_SKIP_MODEL_FEATURE_PREFIXES = ("playbook_", "cc_", "path_", "walk_")

# Raw/un-normalized fields intentionally excluded from the feature warehouse.
_SKIP_CONTEXT_KEYS = {
    "price",
    "levels",
    "distances",
    "high",
    "low",
    "start_price",
    "end_price",
    "trigger_time",
    "first_tick_time",
    "last_tick_time",
    "window_seconds",
    "atr7",
    "atr3",
    "range3",
    "atr_7",
    "atr3_used",
    "atr7_used",
    "range3_used",
    "local",
    "utc",
    "weekday",
    "rule_id",
    "ratio_rule_id",
    "breakout_rule_id",
    "explanation",
    "schema_version",
    "source",
    "detail",
    "candidate",
    "policy",
    "policy_version",
    "playbook_decision",
    "model_opinion",
    "condition_risk",
    "missing_sections",
    "partial",
    "entry_price",
    "range",
    "segment_threshold",
    "high_1h",
    "low_1h",
    "reference_high",
    "reference_low",
    "window_seconds",
}


def _finite(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        out = float(value)
        return out if math.isfinite(out) else None
    return None


def _put(out: Dict[str, Optional[float]], name: str, value: Any) -> None:
    number = _finite(value)
    if number is not None:
        out[name] = number


def _flatten_numeric(
    prefix: str,
    value: Any,
    out: Dict[str, Optional[float]],
    *,
    depth: int = 0,
) -> None:
    if depth > 3:
        return
    if isinstance(value, Mapping):
        for key in sorted(value.keys(), key=str):
            name = str(key)
            if name in _SKIP_CONTEXT_KEYS:
                continue
            child = value[key]
            key_prefix = f"{prefix}_{name}" if prefix else name
            if isinstance(child, Mapping):
                _flatten_numeric(key_prefix, child, out, depth=depth + 1)
            elif isinstance(child, (list, tuple)):
                continue
            else:
                _put(out, key_prefix, child)
        return
    _put(out, prefix, value)


def _one_hot(
    out: Dict[str, Optional[float]],
    prefix: str,
    value: Any,
    vocabulary: Sequence[str],
) -> None:
    text = str(value or "").strip().lower()
    for item in vocabulary:
        out[f"{prefix}_{item}"] = 1.0 if text == item else 0.0


def _section(out: Dict[str, Optional[float]], row: Mapping[str, Any], key: str) -> None:
    section = row.get(key)
    if isinstance(section, Mapping):
        _flatten_numeric(key, section, out)


def extract_v6_features(candidate_row: Mapping[str, Any]) -> Dict[str, Optional[float]]:
    """Build the deterministic causal v6 feature mapping for one candidate arm."""

    out: Dict[str, Optional[float]] = {}
    # Event/identity geometry from the existing causal event feature model.
    model_features = candidate_row.get("model_features")
    if isinstance(model_features, Mapping):
        for key in sorted(model_features.keys(), key=str):
            name = str(key)
            if name in _SKIP_CONTEXT_KEYS:
                continue
            if name.startswith(_SKIP_MODEL_FEATURE_PREFIXES):
                continue
            _put(out, f"evt_{name}", model_features[key])
    # Ensure core arm identity features always exist even for older rows.
    event_id = candidate_row.get("event_id")
    reading = str(candidate_row.get("reading") or "").strip().lower()
    direction = str(candidate_row.get("direction") or "").strip().upper()
    trigger = str(candidate_row.get("trigger_level") or "").strip().lower()
    for idx in (1, 2, 3, 4, 5):
        out[f"evt_event_id_{idx}"] = 1.0 if event_id == idx else 0.0
    out["evt_reading_rotation"] = 1.0 if reading == "rotation" else 0.0
    out["evt_reading_continuation"] = 1.0 if reading == "continuation" else 0.0
    out["evt_side_call"] = 1.0 if direction == "CALL" else 0.0
    out["evt_side_put"] = 1.0 if direction == "PUT" else 0.0
    for level in LEVEL_NAMES:
        out[f"evt_trigger_{level}"] = 1.0 if trigger == level else 0.0

    # Relative distances to trigger-time value/range levels.
    levels = candidate_row.get("levels")
    try:
        entry_price = float(candidate_row.get("entry_price"))
    except (TypeError, ValueError):
        entry_price = None
    if isinstance(levels, Mapping) and entry_price and entry_price > 0:
        atr = _finite(levels.get("atr_7"))
        if atr is not None and atr > 0:
            for level in LEVEL_NAMES:
                level_value = _finite(levels.get(level))
                if level_value is not None:
                    out[f"level_{level}_atr"] = round(
                        (entry_price - level_value) / atr, 8
                    )

    context = candidate_row.get("context_card")
    if isinstance(context, Mapping):
        location = context.get("location")
        if isinstance(location, Mapping):
            _flatten_numeric("cc_location", location, out)
            _one_hot(out, "cc_position", location.get("position_vs_value"), POSITION_VALUES)
            _put(out, "cc_location_available", location.get("available"))
            # distances_atr is nested under location, ensure it is retained.
            d_atr = location.get("distances_atr")
            if isinstance(d_atr, Mapping):
                for key in sorted(d_atr.keys(), key=str):
                    _put(out, f"cc_location_distances_atr_{key}", d_atr[key])
        auction = context.get("auction_state")
        if isinstance(auction, Mapping):
            _flatten_numeric("cc_auction", auction, out)
            _one_hot(out, "cc_auction_label", auction.get("label"), AUCTION_LABELS)
            _put(out, "cc_auction_available", auction.get("available"))
        structure = context.get("structure")
        if isinstance(structure, Mapping):
            _flatten_numeric("cc_structure", structure, out)
            _one_hot(out, "cc_short_term", structure.get("short_term"), SHORT_TERM_VALUES)
            _one_hot(
                out,
                "cc_breakout",
                structure.get("breakout_state"),
                BREAKOUT_STATES,
            )
            _put(out, "cc_structure_available", structure.get("available"))
        volatility = context.get("volatility")
        if isinstance(volatility, Mapping):
            _flatten_numeric("cc_volatility", volatility, out)
            _one_hot(out, "cc_volatility_state", volatility.get("state"), VOLATILITY_STATES)
            _put(out, "cc_volatility_available", volatility.get("available"))
        session = context.get("session")
        if isinstance(session, Mapping):
            _flatten_numeric("cc_session", session, out)
            _one_hot(out, "cc_session_phase", session.get("phase"), SESSION_PHASES)
            _one_hot(out, "cc_weekday", session.get("weekday"), WEEKDAYS)
            _put(out, "cc_session_available", session.get("available"))
        path = context.get("path")
        if isinstance(path, Mapping):
            _put(out, "cc_path_available", path.get("available"))
            _put(out, "cc_path_ticks_used", path.get("path_ticks_used"))
            path_features = path.get("features")
            if isinstance(path_features, Mapping):
                _flatten_numeric("cc_path", path_features, out)
            path_context = path.get("path_context")
            if isinstance(path_context, Mapping):
                _flatten_numeric("cc_path_context", path_context, out)
        walk = context.get("tick_walk_180s")
        if isinstance(walk, Mapping):
            _flatten_numeric("walk", walk, out)
            _one_hot(out, "walk_trend_label", walk.get("trend_label"), WALK_TREND_LABELS)
        # Session/auction availability flags when sections missing.
        for section, flag in (
            ("location", "cc_location_available"),
            ("auction_state", "cc_auction_available"),
            ("structure", "cc_structure_available"),
            ("volatility", "cc_volatility_available"),
            ("session", "cc_session_available"),
            ("path", "cc_path_available"),
        ):
            if flag not in out:
                out[flag] = 0.0
        if "walk_available" not in out:
            out["walk_available"] = 0.0
    else:
        for flag in (
            "cc_location_available",
            "cc_auction_available",
            "cc_structure_available",
            "cc_volatility_available",
            "cc_session_available",
            "cc_path_available",
            "walk_available",
        ):
            out[flag] = 0.0
    return {key: out[key] for key in sorted(out.keys())}


def feature_block(feature_name: str) -> str:
    name = str(feature_name)
    for block, prefixes in V6_FEATURE_BLOCKS.items():
        if any(name.startswith(prefix) for prefix in prefixes):
            return block
    return "other"


def feature_names_for_rows(rows: Iterable[Mapping[str, Any]]) -> List[str]:
    names = set()
    for features in rows:
        if isinstance(features, Mapping):
            names.update(str(key) for key in features.keys())
    return sorted(names)


def sanitize_feature_value(value: Any) -> Optional[float]:
    return _finite(value)


def estimate_feature_coverage(
    feature_rows: Iterable[Mapping[str, Optional[float]]],
) -> Dict[str, Dict[str, Any]]:
    counts: Dict[str, Dict[str, Any]] = {}
    total = 0
    for features in feature_rows:
        total += 1
        for key, value in (features or {}).items():
            entry = counts.setdefault(key, {"present": 0, "numeric": 0})
            entry["present"] += 1
            if _finite(value) is not None:
                entry["numeric"] += 1
    report = {}
    for key in sorted(counts):
        item = counts[key]
        report[key] = {
            "present": item["present"],
            "numeric": item["numeric"],
            "presence_rate": round(item["present"] / total, 6) if total else 0.0,
            "numeric_rate": round(item["numeric"] / total, 6) if total else 0.0,
            "block": feature_block(key),
        }
    return report


__all__ = [
    "V6_FEATURE_BLOCKS",
    "V6_FEATURE_SCHEMA_VERSION",
    "estimate_feature_coverage",
    "extract_v6_features",
    "feature_block",
    "feature_names_for_rows",
    "sanitize_feature_value",
]
