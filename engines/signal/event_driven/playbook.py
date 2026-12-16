"""Static playbook definitions, matching predicates, and manual scorecard.

A playbook bundle is versioned and frozen; this module contains the pure
matching/scoring logic shared by the offline playbook creation tool and the
future runtime matcher.  It does not read files or contact the broker.
"""

from __future__ import annotations

import math
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .path_features import PATH_FEATURES

PLAYBOOK_SCHEMA_VERSION = "1.0.0"
SCORECARD_SCHEMA_VERSION = "1.0.0"
DEFAULT_PAYOUT = 0.86
BREAKEVEN = 1.0 / (1.0 + DEFAULT_PAYOUT)

AXIS_DEFINITIONS: Tuple[Dict[str, Any], ...] = (
    {
        "id": "location",
        "name": "Location",
        "max_score": 3,
        "question": "Is this at a meaningful reference with a clear invalidation?",
        "inputs": [
            "location.position_vs_value",
            "location.distances_atr",
            "location.outside_value_atr",
            "location.range_pos_8",
            "location.zone_3",
        ],
        "raw_formula_id": "location_reference_strength_v1",
    },
    {
        "id": "context",
        "name": "Context",
        "max_score": 3,
        "question": "Does the auction state support this reading?",
        "inputs": [
            "auction_state.label",
            "auction_state.evidence",
            "structure.poc_migration_3v7",
            "structure.va_overlap_3v7",
        ],
        "raw_formula_id": "auction_support_v1",
    },
    {
        "id": "trigger",
        "name": "Trigger",
        "max_score": 3,
        "question": "Is there explicit rejection/acceptance/follow-through evidence?",
        "inputs": [
            "tick_walk_180s.final_30s_impulse_atr3",
            "tick_walk_180s.range_position",
            "auction_state.evidence.acceptance_time_ratio",
            "auction_state.evidence.time_outside_value_8",
        ],
        "raw_formula_id": "trigger_evidence_v1",
    },
    {
        "id": "structure",
        "name": "Structure",
        "max_score": 2,
        "question": "Is there a breakout/failed-breakout/rotation structure?",
        "inputs": [
            "structure.short_term",
            "structure.breakout_state",
            "structure.failed_breakout",
            "structure.one_hour.break_state",
        ],
        "raw_formula_id": "structure_alignment_v1",
    },
    {
        "id": "volatility_session",
        "name": "Volatility / session",
        "max_score": 2,
        "question": "Is volatility suitable and is the time window acceptable?",
        "inputs": [
            "volatility.state",
            "volatility.atr_7_pct_price",
            "volatility.range_3_atr",
            "volatility.recent_range_ratio",
            "session.phase",
        ],
        "raw_formula_id": "volatility_session_fit_v1",
    },
    {
        "id": "risk_expectancy",
        "name": "Risk / expectancy",
        "max_score": 2,
        "question": "Does the manual probability estimate clear breakeven with margin?",
        "inputs": ["playbook_profile.probability_estimate", "payout_rate"],
        "raw_formula_id": "empirical_probability_ev_v1",
    },
    {
        "id": "path_180s",
        "name": "Path / 180s walk",
        "max_score": 2,
        "question": "Does the 180s pre-trigger context support this setup?",
        "inputs": [
            "tick_walk_180s.aligned_with_side",
            "tick_walk_180s.against_side",
            "tick_walk_180s.net_move_atr3",
            "tick_walk_180s.trend_persistence",
            "tick_walk_180s.final_30s_impulse_atr3",
            "tick_walk_180s.range_position",
        ],
        "raw_formula_id": "path_180s_support_v1",
    },
)
AXIS_IDS: Tuple[str, ...] = tuple(str(axis["id"]) for axis in AXIS_DEFINITIONS)
AXIS_MAX: Dict[str, int] = {
    str(axis["id"]): int(axis["max_score"]) for axis in AXIS_DEFINITIONS
}
TOTAL_MAX_SCORE = sum(AXIS_MAX.values())


def _get(row: Mapping[str, Any], field: str, default: Any = None) -> Any:
    if field in row:
        return row.get(field)
    value: Any = row
    for part in str(field).split("."):
        if isinstance(value, Mapping):
            value = value.get(part)
        else:
            value = getattr(value, part, None)
        if value is None:
            return default
    return value


def _num(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _bool(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes"):
            return True
        if lowered in ("false", "0", "no"):
            return False
        return None
    if isinstance(value, (int, float)):
        return bool(value)
    return None


def match_predicate(row: Mapping[str, Any], spec: Optional[Mapping[str, Any]]) -> bool:
    """Evaluate a deterministic playbook predicate against one flat row/card."""
    if not spec:
        return True
    if not isinstance(spec, Mapping):
        return False
    if "all" in spec:
        return all(match_predicate(row, item) for item in spec.get("all") or ())
    if "any" in spec:
        return any(match_predicate(row, item) for item in spec.get("any") or ())
    if "not" in spec:
        return not match_predicate(row, spec.get("not"))
    field = str(spec.get("field", ""))
    if not field:
        return False
    op = str(spec.get("op", "eq")).lower()
    expected = spec.get("value")
    actual = _get(row, field)
    if op == "exists":
        return actual is not None
    if op == "is_true":
        return _bool(actual) is True
    if op == "is_false":
        return _bool(actual) is False
    if op in ("eq", "ne"):
        equal = actual == expected
        if actual is None and expected is None:
            equal = True
        return equal if op == "eq" else not equal
    if op in ("in", "not_in"):
        values = expected if isinstance(expected, (list, tuple, set)) else [expected]
        present = actual in values
        return present if op == "in" else not present
    if op == "between":
        left = _num(actual)
        bounds = expected if isinstance(expected, (list, tuple)) else []
        if left is None or len(bounds) != 2:
            return False
        low = _num(bounds[0])
        high = _num(bounds[1])
        if low is None or high is None:
            return False
        return low <= left <= high
    left = _num(actual)
    right = _num(expected)
    if left is None or right is None:
        return False
    if op == "gt":
        return left > right
    if op == "gte":
        return left >= right
    if op == "lt":
        return left < right
    if op == "lte":
        return left <= right
    if op == "abs_gt":
        return abs(left) > right
    if op == "abs_gte":
        return abs(left) >= right
    if op == "abs_lt":
        return abs(left) < right
    if op == "abs_lte":
        return abs(left) <= right
    return False


def evaluate_vetoes(
    row: Mapping[str, Any],
    vetoes: Sequence[Mapping[str, Any]],
) -> List[str]:
    """Return triggered veto ids/labels (empty means no veto)."""
    triggered: List[str] = []
    for veto in vetoes or ():
        if not isinstance(veto, Mapping):
            continue
        if "when" in veto:
            condition = veto.get("when")
        else:
            condition = veto
        if match_predicate(row, condition):
            triggered.append(
                str(veto.get("id") or veto.get("rule_id") or veto.get("reason") or "veto")
            )
    return triggered


def match_playbook_dna(row: Mapping[str, Any], playbook: Mapping[str, Any]) -> bool:
    dna = playbook.get("dna") or {}
    event_ids = dna.get("event_ids")
    if event_ids is not None and int(row.get("event_id", -1)) not in {int(v) for v in event_ids}:
        return False
    readings = dna.get("readings")
    if readings is not None and str(row.get("reading")) not in {str(v) for v in readings}:
        return False
    triggers = dna.get("trigger_levels")
    if triggers is not None and str(row.get("trigger_level")) not in {str(v) for v in triggers}:
        return False
    directions = dna.get("directions")
    if directions is not None and str(row.get("direction")).upper() not in {
        str(v).upper() for v in directions
    }:
        return False
    return True


def match_playbook(
    row: Mapping[str, Any],
    playbook: Mapping[str, Any],
    *,
    global_vetoes: Sequence[Mapping[str, Any]] = (),
    apply_vetoes: bool = True,
) -> Tuple[bool, List[str], List[str]]:
    """Return (matched, fired_global_vetoes, fired_playbook_vetoes)."""
    if not match_playbook_dna(row, playbook):
        return False, [], []
    if not match_predicate(row, playbook.get("match")):
        return False, [], []
    global_hits = evaluate_vetoes(row, global_vetoes) if apply_vetoes else []
    playbook_hits = evaluate_vetoes(row, playbook.get("vetoes") or ()) if apply_vetoes else []
    if global_hits or playbook_hits:
        return False, global_hits, playbook_hits
    return True, [], []


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _reading(row: Mapping[str, Any]) -> str:
    return str(row.get("reading") or "").lower()


def _side_sign(row: Mapping[str, Any]) -> int:
    return 1 if str(row.get("direction") or "").upper() == "CALL" else -1


def _raw_location(row: Mapping[str, Any]) -> Tuple[float, Dict[str, Any]]:
    dist_poc = _num(_get(row, "location.distances_atr.dist_poc_3_atr"))
    outside = _num(_get(row, "location.outside_value_atr"))
    range_pos = _num(_get(row, "location.range_pos_8"))
    values = {
        "dist_poc_3_atr": dist_poc,
        "outside_value_atr": outside,
        "range_pos_8": range_pos,
        "position_vs_value": _get(row, "location.position_vs_value"),
    }
    d = _clamp01((abs(dist_poc) if dist_poc is not None else 0.0) / 1.5)
    o = _clamp01(abs(outside) if outside is not None else 0.0)
    r = _clamp01(abs((range_pos if range_pos is not None else 0.5) - 0.5) * 2.0)
    raw = 0.4 * d + 0.3 * o + 0.3 * r
    return raw, values


def _raw_context(row: Mapping[str, Any]) -> Tuple[float, Dict[str, Any]]:
    label = str(_get(row, "auction_state.label") or "unclear").lower()
    reading = _reading(row)
    if reading == "continuation":
        support = {
            "trend": 1.0,
            "acceptance": 1.0,
            "probe": 0.45,
            "rejection": 0.15,
            "balance": 0.10,
            "unclear": 0.0,
        }.get(label, 0.0)
    else:
        support = {
            "balance": 1.0,
            "rejection": 1.0,
            "probe": 0.35,
            "acceptance": 0.15,
            "trend": 0.0,
            "unclear": 0.0,
        }.get(label, 0.0)
    return support, {
        "auction_label": label,
        "reading": reading,
        "auction_rule_id": _get(row, "auction_state.rule_id"),
    }


def _raw_trigger(row: Mapping[str, Any]) -> Tuple[float, Dict[str, Any]]:
    side = _side_sign(row)
    acceptance = _num(_get(row, "auction_state.evidence.acceptance_time_ratio")) or 0.0
    outside = _num(_get(row, "auction_state.evidence.time_outside_value_8")) or 0.0
    final30 = _num(_get(row, "tick_walk_180s.final_30s_impulse_atr3")) or 0.0
    favorable_impulse = _clamp01(side * final30)
    if _reading(row) == "continuation":
        raw = 0.5 * _clamp01(acceptance) + 0.5 * favorable_impulse
    else:
        raw = 0.5 * _clamp01(outside * (1.0 - _clamp01(acceptance))) + 0.5 * favorable_impulse
    return raw, {
        "acceptance_time_ratio": acceptance,
        "time_outside_value_8": outside,
        "final_30s_impulse_atr3": final30,
        "favorable_impulse": favorable_impulse,
    }


def _raw_structure(row: Mapping[str, Any]) -> Tuple[float, Dict[str, Any]]:
    failed = _bool(_get(row, "structure.failed_breakout"))
    breakout = str(_get(row, "structure.breakout_state") or "none")
    short_term = str(_get(row, "structure.short_term") or "unclear")
    if _reading(row) == "continuation":
        if failed is True:
            raw = 0.0
        elif breakout in ("breaking_up", "breaking_down"):
            raw = 1.0
        elif short_term in ("HH/HL", "LH/LL"):
            raw = 0.65
        else:
            raw = 0.35
    else:
        if failed is True:
            raw = 1.0
        elif breakout == "none" and short_term in ("mixed", "HH/HL", "LH/LL"):
            raw = 0.55
        elif breakout == "none":
            raw = 0.35
        else:
            raw = 0.20
    return raw, {
        "short_term": short_term,
        "breakout_state": breakout,
        "failed_breakout": failed,
    }


def _raw_vol_session(row: Mapping[str, Any]) -> Tuple[float, Dict[str, Any]]:
    vol = str(_get(row, "volatility.state") or "unclear").lower()
    phase = str(_get(row, "session.phase") or "unknown").lower()
    vol_score = {
        "active": 1.0,
        "expanding": 1.0,
        "stable": 0.60,
        "contracting": 0.40,
        "dead": 0.0,
        "unclear": 0.20,
    }.get(vol, 0.20)
    sess_score = {
        "first_hour": 1.0,
        "midday": 1.0,
        "open": 1.0,
        "close": 0.60,
        "unknown": 0.50,
        "pre_close": 0.0,
        "closed": 0.0,
    }.get(phase, 0.50)
    return 0.5 * vol_score + 0.5 * sess_score, {
        "volatility_state": vol,
        "session_phase": phase,
    }


def _raw_path(row: Mapping[str, Any]) -> Tuple[float, Dict[str, Any]]:
    side = _side_sign(row)
    aligned = _bool(_get(row, "tick_walk_180s.aligned_with_side"))
    against = _bool(_get(row, "tick_walk_180s.against_side"))
    persistence = _clamp01(_num(_get(row, "tick_walk_180s.trend_persistence")) or 0.0)
    net_atr = _num(_get(row, "tick_walk_180s.net_move_atr3")) or 0.0
    final30 = _num(_get(row, "tick_walk_180s.final_30s_impulse_atr3")) or 0.0
    favor_impulse = _clamp01(side * final30)
    if _reading(row) == "continuation":
        directional = 1.0 if aligned is True else 0.0
    else:
        directional = 1.0 if against is True else 0.35 if aligned is True else 0.0
    magnitude = _clamp01(abs(net_atr))
    raw = 0.45 * directional + 0.30 * persistence + 0.15 * magnitude + 0.10 * favor_impulse
    return raw, {
        "aligned_with_side": aligned,
        "against_side": against,
        "trend_persistence": persistence,
        "net_move_atr3": net_atr,
        "final_30s_impulse_atr3": final30,
    }


LOCATION_AXIS_FEATURES: Tuple[str, ...] = (
    "location.zone_3",
    "location.outside_value_atr",
    "location.range_pos_8",
    "location.distances_atr.dist_poc_3_atr",
    "location.distances_atr.dist_vah_3_atr",
    "location.distances_atr.dist_val_3_atr",
    "location.distances_atr.dist_high_3_atr",
    "location.distances_atr.dist_low_3_atr",
    "location.distances_atr.dist_high_7_atr",
    "location.distances_atr.dist_low_7_atr",
)
CONTEXT_AXIS_FEATURES: Tuple[str, ...] = (
    "auction_state.evidence.va_overlap_3v7",
    "auction_state.evidence.poc_migration_3v7",
    "auction_state.evidence.acceptance_time_ratio",
    "auction_state.evidence.time_outside_value_8",
    "auction_state.evidence.roc_3",
    "auction_state.evidence.roc_7",
    "structure.poc_migration_3v7",
    "structure.va_overlap_3v7",
    "derived.auction_support",
)
TRIGGER_AXIS_FEATURES: Tuple[str, ...] = tuple(
    f"path_feature.{name}" for name in PATH_FEATURES
) + (
    "auction_state.evidence.acceptance_time_ratio",
    "auction_state.evidence.time_outside_value_8",
    "tick_walk_180s.final_30s_impulse_atr3",
    "tick_walk_180s.range_position",
)
STRUCTURE_AXIS_FEATURES: Tuple[str, ...] = (
    "derived.structure_hh_hl",
    "derived.structure_lh_ll",
    "derived.structure_mixed",
    "derived.breakout_breaking_up",
    "derived.breakout_breaking_down",
    "derived.breakout_failed_up",
    "derived.breakout_failed_down",
    "structure.failed_breakout",
    "structure.one_hour.ready",
    "structure.one_hour.break_direction",
    "structure.poc_migration_3v7",
    "structure.va_overlap_3v7",
)
VOL_SESSION_AXIS_FEATURES: Tuple[str, ...] = (
    "derived.vol_active",
    "derived.vol_expanding",
    "derived.vol_contracting",
    "derived.vol_stable",
    "derived.vol_dead",
    "derived.session_first_hour",
    "derived.session_midday",
    "derived.session_close",
    "volatility.atr_7_pct_price",
    "volatility.range_3_atr",
    "volatility.recent_range_ratio",
    "session.minutes_since_open",
    "session.minutes_to_close",
)
PATH_180S_AXIS_FEATURES: Tuple[str, ...] = (
    "tick_walk_180s.net_move_atr3",
    "tick_walk_180s.range_position",
    "tick_walk_180s.trend_persistence",
    "tick_walk_180s.final_30s_impulse_atr3",
    "tick_walk_180s.max_favorable_excursion_atr3",
    "tick_walk_180s.max_adverse_excursion_atr3",
    "tick_walk_180s.aligned_with_side",
    "tick_walk_180s.against_side",
    "tick_walk_180s.abs_net_move_atr3",
)
RISK_AXIS_FEATURES: Tuple[str, ...] = (
    LOCATION_AXIS_FEATURES
    + CONTEXT_AXIS_FEATURES
    + TRIGGER_AXIS_FEATURES
    + STRUCTURE_AXIS_FEATURES
    + VOL_SESSION_AXIS_FEATURES
    + PATH_180S_AXIS_FEATURES
)
AXIS_FEATURE_NAMES: Dict[str, Tuple[str, ...]] = {
    "location": LOCATION_AXIS_FEATURES,
    "context": CONTEXT_AXIS_FEATURES,
    "trigger": TRIGGER_AXIS_FEATURES,
    "structure": STRUCTURE_AXIS_FEATURES,
    "volatility_session": VOL_SESSION_AXIS_FEATURES,
    "path_180s": PATH_180S_AXIS_FEATURES,
    "risk_expectancy": RISK_AXIS_FEATURES,
}


def axis_feature_vector(row: Mapping[str, Any], axis_id: str) -> Dict[str, Optional[float]]:
    """Extract the reproducible causal feature vector for one scorecard axis."""
    names = AXIS_FEATURE_NAMES.get(axis_id, ())
    values: Dict[str, Optional[float]] = {}
    reading = _reading(row)
    side = _side_sign(row)
    for name in names:
        if name == "derived.auction_support":
            label = str(_get(row, "auction_state.label") or "unclear").lower()
            if reading == "continuation":
                map_value = {
                    "trend": 1.0,
                    "acceptance": 1.0,
                    "probe": 0.45,
                    "rejection": 0.15,
                    "balance": 0.10,
                    "unclear": 0.0,
                }.get(label, 0.0)
            else:
                map_value = {
                    "balance": 1.0,
                    "rejection": 1.0,
                    "probe": 0.35,
                    "acceptance": 0.15,
                    "trend": 0.0,
                    "unclear": 0.0,
                }.get(label, 0.0)
            values[name] = map_value
        elif name == "derived.structure_hh_hl":
            values[name] = 1.0 if _get(row, "structure.short_term") == "HH/HL" else 0.0
        elif name == "derived.structure_lh_ll":
            values[name] = 1.0 if _get(row, "structure.short_term") == "LH/LL" else 0.0
        elif name == "derived.structure_mixed":
            values[name] = 1.0 if _get(row, "structure.short_term") == "mixed" else 0.0
        elif name == "derived.breakout_breaking_up":
            values[name] = 1.0 if _get(row, "structure.breakout_state") == "breaking_up" else 0.0
        elif name == "derived.breakout_breaking_down":
            values[name] = 1.0 if _get(row, "structure.breakout_state") == "breaking_down" else 0.0
        elif name == "derived.breakout_failed_up":
            values[name] = 1.0 if _get(row, "structure.breakout_state") == "failed_up" else 0.0
        elif name == "derived.breakout_failed_down":
            values[name] = 1.0 if _get(row, "structure.breakout_state") == "failed_down" else 0.0
        elif name == "derived.vol_active":
            values[name] = 1.0 if _get(row, "volatility.state") == "active" else 0.0
        elif name == "derived.vol_expanding":
            values[name] = 1.0 if _get(row, "volatility.state") == "expanding" else 0.0
        elif name == "derived.vol_contracting":
            values[name] = 1.0 if _get(row, "volatility.state") == "contracting" else 0.0
        elif name == "derived.vol_stable":
            values[name] = 1.0 if _get(row, "volatility.state") == "stable" else 0.0
        elif name == "derived.vol_dead":
            values[name] = 1.0 if _get(row, "volatility.state") == "dead" else 0.0
        elif name == "derived.session_first_hour":
            values[name] = 1.0 if _get(row, "session.phase") == "first_hour" else 0.0
        elif name == "derived.session_midday":
            values[name] = 1.0 if _get(row, "session.phase") == "midday" else 0.0
        elif name == "derived.session_close":
            values[name] = 1.0 if _get(row, "session.phase") == "close" else 0.0
        elif name == "structure.failed_breakout":
            values[name] = 1.0 if _bool(_get(row, name)) else 0.0
        elif name in (
            "tick_walk_180s.aligned_with_side",
            "tick_walk_180s.against_side",
        ):
            boolean = _bool(_get(row, name))
            values[name] = None if boolean is None else (1.0 if boolean else 0.0)
        else:
            values[name] = _num(_get(row, name))
    return values


def _sigmoid(value: float) -> float:
    if value >= 0:
        return 1.0 / (1.0 + math.exp(-min(value, 709.0)))
    exp = math.exp(max(value, -709.0))
    return exp / (1.0 + exp)


def _score_axis_model(
    model: Mapping[str, Any], row: Mapping[str, Any], axis_id: str
) -> Tuple[float, Dict[str, Any]]:
    features = list(model.get("feature_names") or ())
    coefficients = list(model.get("coefficients") or ())
    means = list(model.get("means") or ())
    scales = list(model.get("scales") or ())
    vector = axis_feature_vector(row, axis_id)
    logit = float(model.get("intercept", 0.0) or 0.0)
    contributions: List[Tuple[float, str, float]] = []
    for index, name in enumerate(features):
        coefficient = float(coefficients[index]) if index < len(coefficients) else 0.0
        mean = float(means[index]) if index < len(means) else 0.0
        scale = float(scales[index]) if index < len(scales) else 1.0
        raw = vector.get(name)
        normalized = 0.0 if raw is None else (float(raw) - mean) / (scale if abs(scale) > 1e-12 else 1.0)
        contribution = coefficient * normalized
        logit += contribution
        contributions.append((contribution, name, float(raw) if raw is not None else float("nan")))
    probability = _sigmoid(logit)
    contributions.sort(key=lambda item: abs(item[0]), reverse=True)
    return probability, {
        "logit": round(logit, 6),
        "model": "calibrated_logistic",
        "top_contributions": [
            {
                "feature": name,
                "value": None if math.isnan(value) else round(value, 6),
                "contribution": round(contribution, 6),
            }
            for contribution, name, value in contributions[:5]
        ],
    }


def raw_axis_value(
    axis_id: str,
    row: Mapping[str, Any],
    profile: Optional[Mapping[str, Any]] = None,
) -> Tuple[float, Dict[str, Any]]:
    profile = profile or {}
    models = profile.get("axis_models") or {}
    model = models.get(axis_id)
    if isinstance(model, Mapping) and model.get("coefficients"):
        return _score_axis_model(model, row, axis_id)
    if axis_id == "location":
        return _raw_location(row)
    if axis_id == "context":
        return _raw_context(row)
    if axis_id == "trigger":
        return _raw_trigger(row)
    if axis_id == "structure":
        return _raw_structure(row)
    if axis_id == "volatility_session":
        return _raw_vol_session(row)
    if axis_id == "path_180s":
        return _raw_path(row)
    if axis_id == "risk_expectancy":
        profile = profile or {}
        probability = _num(profile.get("probability_estimate"))
        if probability is None:
            probability = 0.0
        return float(probability), {
            "probability_estimate": probability,
            "source": profile.get("probability_source", "discovery_empirical"),
        }
    raise ValueError(f"Unknown scorecard axis: {axis_id}")


def score_row(
    row: Mapping[str, Any],
    playbook_id: str,
    scorecard: Mapping[str, Any],
    *,
    global_vetoes: Sequence[Mapping[str, Any]] = (),
    playbook_vetoes: Sequence[Mapping[str, Any]] = (),
) -> Dict[str, Any]:
    """Score one matched row with the manual scorecard profile."""
    profiles = scorecard.get("playbook_profiles") or {}
    profile = profiles.get(playbook_id) or {}
    thresholds_by_axis = profile.get("axis_thresholds") or {}
    axis_results: Dict[str, Any] = {}
    total = 0
    for axis in scorecard.get("axes") or AXIS_DEFINITIONS:
        axis_id = str(axis["id"])
        max_score = int(axis["max_score"])
        raw, evidence = raw_axis_value(axis_id, row, profile)
        thresholds = [
            float(value)
            for value in (thresholds_by_axis.get(axis_id) or [])
            if _num(value) is not None
        ]
        score = sum(1 for threshold in thresholds if raw >= threshold)
        score = min(max_score, max(0, int(score)))
        total += score
        axis_results[axis_id] = {
            "score": score,
            "max_score": max_score,
            "raw": round(float(raw), 6),
            "thresholds": thresholds,
            "rule_id": axis.get("raw_formula_id"),
            "evidence": evidence,
        }
    vetoes = evaluate_vetoes(row, global_vetoes) + evaluate_vetoes(row, playbook_vetoes)
    min_total = int(profile.get("recommended_min_total", 0) or 0)
    axis_mins = profile.get("recommended_axis_minimums") or {}
    failed_axis_mins = [
        axis_id
        for axis_id, minimum in axis_mins.items()
        if int(axis_results.get(axis_id, {}).get("score", 0)) < int(minimum)
    ]
    passed = not vetoes and total >= min_total and not failed_axis_mins
    return {
        "playbook_id": playbook_id,
        "axes": axis_results,
        "total_score": total,
        "total_max": sum(int(axis["max_score"]) for axis in scorecard.get("axes") or AXIS_DEFINITIONS),
        "min_total": min_total,
        "failed_axis_minimums": failed_axis_mins,
        "vetoes": vetoes,
        "passed": passed,
        "probability_estimate": profile.get("probability_estimate"),
        "probability_source": profile.get("probability_source"),
    }


def _quantile(values: Sequence[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return ordered[0]
    position = max(0.0, min(1.0, float(q))) * (len(ordered) - 1)
    lower = int(math.floor(position))
    upper = int(math.ceil(position))
    if lower == upper:
        return ordered[lower]
    fraction = position - lower
    return ordered[lower] * (1.0 - fraction) + ordered[upper] * fraction


def calibrate_axis_thresholds(
    values: Sequence[float],
    max_score: int,
) -> List[float]:
    if max_score <= 0:
        return []
    if not values:
        return [0.0] * max_score
    thresholds = []
    for index in range(1, max_score + 1):
        raw = _quantile(values, index / float(max_score + 1))
        thresholds.append(round(float(raw), 6))
    return thresholds


__all__ = [
    "AXIS_DEFINITIONS",
    "AXIS_FEATURE_NAMES",
    "AXIS_IDS",
    "AXIS_MAX",
    "axis_feature_vector",
    "BREAKEVEN",
    "DEFAULT_PAYOUT",
    "PLAYBOOK_SCHEMA_VERSION",
    "SCORECARD_SCHEMA_VERSION",
    "TOTAL_MAX_SCORE",
    "calibrate_axis_thresholds",
    "evaluate_vetoes",
    "match_playbook",
    "match_playbook_dna",
    "match_predicate",
    "raw_axis_value",
    "score_row",
]
