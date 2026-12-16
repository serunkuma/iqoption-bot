"""Offline gold manual-profile fitting and split-respecting backtests.

Everything here is read-only over a discovery parquet produced by
``tools playbook scan`` and writes reports under ``data/analysis/manual``.
The fitted profile files are ordinary schema-5 manual calibration files.
"""

from __future__ import annotations

import json
import math
import time
from collections import Counter, defaultdict, deque
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from engines.signal.event_driven.calibration import EventDrivenCalibration
from engines.signal.event_driven.decision import (
    EVIDENCE_NAMES,
    CalibrationCurve,
    DecisionSettings,
    EvidenceCaps,
    compute_evidence,
)
from engines.signal.event_driven.playbook_matcher import (
    classify_probability_band,
    probability_admission,
)
from engines.risk.condition import (
    condition_candidate_keys,
    condition_entry,
    condition_facts,
    condition_wait_status,
    new_condition_state,
    record_realized_outcome,
    record_shadow_outcome,
    resolve_condition,
    roll_condition_day,
)

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PARQUET = ROOT / "data" / "playbooks" / "v1" / "discovery" / "XAUUSD_op.parquet"
MANUAL_CONFIG_ROOT = ROOT / "config" / "manual"
ANALYSIS_ROOT = ROOT / "data" / "analysis" / "manual"

PAYOUT = 0.86
BREAKEVEN = 1.0 / (1.0 + PAYOUT)
BAND_NAMES = ("below_breakeven", "edge_low", "edge_moderate", "edge_high")


# ---------------------------------------------------------------------------
# Row -> engine-shaped inputs


def _num(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _bool(value: Any) -> Optional[bool]:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    try:
        if isinstance(value, float) and math.isnan(value):
            return None
    except TypeError:
        pass
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "1", "yes"):
            return True
        if text in ("false", "0", "no"):
            return False
        return None
    return bool(value)


def features_from_row(row: Mapping[str, Any]) -> Dict[str, Any]:
    """Return event features keyed without the ``event_feature.`` prefix."""
    features: Dict[str, Any] = {}
    for key, value in row.items():
        if not str(key).startswith("event_feature."):
            continue
        name = str(key).split(".", 1)[1]
        number = _num(value)
        if number is not None:
            features[name] = number
    return features


def walk_from_row(row: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    available = _bool(row.get("tick_walk_180s.available"))
    if not available:
        return None
    return {
        "available": True,
        "net_move_atr3": _num(row.get("tick_walk_180s.net_move_atr3")),
        "trend_persistence": _num(row.get("tick_walk_180s.trend_persistence")),
        "max_favorable_excursion_atr3": _num(
            row.get("tick_walk_180s.max_favorable_excursion_atr3")
        ),
        "max_adverse_excursion_atr3": _num(
            row.get("tick_walk_180s.max_adverse_excursion_atr3")
        ),
        "aligned_with_side": _bool(row.get("tick_walk_180s.aligned_with_side")),
        "against_side": _bool(row.get("tick_walk_180s.against_side")),
    }


def direction_for(row: Mapping[str, Any]) -> int:
    return 1 if str(row.get("direction") or "").upper() == "CALL" else -1


def family_for(row: Mapping[str, Any]) -> str:
    try:
        event_id = int(row.get("event_id"))
    except (TypeError, ValueError):
        event_id = 0
    return f"{event_id}:{str(row.get('reading') or '').lower()}"


def row_evidence(
    row: Mapping[str, Any], caps: EvidenceCaps
) -> Dict[str, float]:
    return compute_evidence(
        features_from_row(row),
        str(row.get("reading") or "").lower(),
        direction_for(row),
        caps,
        walk=walk_from_row(row),
    )


# ---------------------------------------------------------------------------
# Data-derived caps, weights, calibration, and bands


def _p90(values: Sequence[float], fallback: float) -> float:
    if not values:
        return float(fallback)
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(round(0.90 * (len(ordered) - 1))))
    value = float(ordered[index])
    return value if math.isfinite(value) and value > 1e-9 else float(fallback)


def _p_quantile(
    values: Sequence[float], quantile: float, fallback: float
) -> float:
    if not values:
        return float(fallback)
    ordered = sorted(values)
    q = max(0.0, min(1.0, float(quantile)))
    index = min(len(ordered) - 1, int(round(q * (len(ordered) - 1))))
    value = float(ordered[index])
    return value if math.isfinite(value) and value > 1e-9 else float(fallback)


def derive_caps(
    discovery_rows: Sequence[Mapping[str, Any]], *, quantile: float = 0.90
) -> EvidenceCaps:
    """Derive evidence scales from discovery-only raw measurements."""
    defaults = EvidenceCaps()
    buckets: Dict[str, List[float]] = defaultdict(list)
    for row in discovery_rows:
        if row.get("outcome") not in ("win", "loss"):
            continue
        features = features_from_row(row)
        direction = direction_for(row)
        walk = walk_from_row(row) or {}
        reading = str(row.get("reading") or "").lower()
        outside = _num(features.get("outside_value_3_atr"))
        if outside is not None:
            buckets["location"].append(abs(outside))
        acceptance = _num(features.get("time_outside_value_8"))
        if acceptance is not None:
            buckets["acceptance"].append(acceptance)
        push = _num(features.get("roc_8"))
        accel = _num(features.get("accel_8")) or 0.0
        if push is not None:
            favorable = max(0.0, push * direction)
            if favorable > 0:
                buckets["turn"].append(favorable)
            drive = max(0.0, push * direction + max(0.0, accel * direction))
            if drive > 0:
                buckets["drive"].append(drive)
        range_3 = _num(features.get("range_3_atr"))
        if range_3 is not None and range_3 > 0:
            buckets["coiling"].append(range_3)
        if reading == "rotation":
            overlap = _num(features.get("va_overlap_3v7"))
            if overlap is not None and overlap > 0:
                buckets["relation"].append(overlap)
        else:
            migration = _num(features.get("poc_migration_3v7"))
            if migration is not None:
                value = max(0.0, migration * direction)
                if value > 0:
                    buckets["relation"].append(value)
        control = _num(features.get("control_z_1h"))
        spell = _num(features.get("spell_minutes"))
        if control is not None:
            favorable = max(0.0, control * direction)
            if favorable > 0:
                buckets["leader"].append(favorable)
            if spell is not None and abs(spell) > 0:
                buckets["spell"].append(abs(spell))
        net = _num(walk.get("net_move_atr3"))
        if net is not None:
            favorable = max(0.0, net * direction)
            if favorable > 0:
                buckets["walk_alignment"].append(favorable)
        mfe = _num(walk.get("max_favorable_excursion_atr3"))
        mae = _num(walk.get("max_adverse_excursion_atr3"))
        if mfe is not None and mae is not None:
            footprint = max(0.0, mfe - abs(mae))
            if footprint > 0:
                buckets["walk_footprint"].append(footprint)
    def q(values: Sequence[float], fallback: float) -> float:
        return _p_quantile(values, quantile, fallback)

    caps = {
        "location": q(buckets["location"], defaults.location),
        "acceptance": q(buckets["acceptance"], defaults.acceptance),
        "turn": q(buckets["turn"], defaults.turn),
        "drive": q(buckets["drive"], defaults.drive),
        "coiling": q(buckets["coiling"], defaults.coiling),
        "relation": q(buckets["relation"], defaults.relation),
        "leader": q(buckets["leader"], defaults.leader),
        "spell": q(buckets["spell"], defaults.spell),
        "edge_visits": defaults.edge_visits,
        "walk_alignment": q(buckets["walk_alignment"], defaults.walk_alignment),
        "walk_persistence": 1.0,
        "walk_footprint": q(buckets["walk_footprint"], defaults.walk_footprint),
    }
    return EvidenceCaps(**caps)


def _fit_nonnegative_logistic(
    matrix: Sequence[Sequence[float]],
    labels: Sequence[int],
    *,
    l2: float = 0.05,
) -> Optional[Tuple[List[float], float]]:
    if len(labels) < 30 or len(set(labels)) < 2:
        return None
    import numpy as np
    from scipy.optimize import minimize
    from scipy.special import expit

    x = np.asarray(matrix, dtype=float)
    y = np.asarray(labels, dtype=float)
    feature_count = x.shape[1]
    base = max(1e-4, min(1.0 - 1e-4, float(y.mean())))
    start = np.asarray(
        [0.1] * feature_count + [math.log(base / (1.0 - base))], dtype=float
    )
    bounds = [(0.0, None)] * feature_count + [(None, None)]

    def loss_and_grad(vector: "np.ndarray") -> Tuple[float, "np.ndarray"]:
        weights = vector[:feature_count]
        intercept = vector[feature_count]
        logits = x @ weights + intercept
        # Stable logistic loss.
        loss = float(
            np.mean(
                np.logaddexp(0.0, logits) - y * logits
            )
            + 0.5 * l2 * float(weights @ weights)
        )
        errors = expit(logits) - y
        grad_w = (x.T @ errors) / len(y) + l2 * weights
        grad_b = float(np.mean(errors))
        return loss, np.concatenate([grad_w, np.asarray([grad_b])])

    result = minimize(
        loss_and_grad,
        start,
        jac=True,
        method="L-BFGS-B",
        bounds=bounds,
        options={"maxiter": 400},
    )
    if not result.success and result.status not in (0, 1):
        return None
    weights = [max(0.0, float(value)) for value in result.x[:feature_count]]
    intercept = float(result.x[feature_count])
    return weights, intercept


def _fit_curve(scores: Sequence[float], labels: Sequence[int]) -> CalibrationCurve:
    """Fit a monotone logistic map from weighted score to win probability."""
    if len(scores) < 30 or len(set(labels)) < 2:
        return CalibrationCurve()
    import numpy as np
    from scipy.optimize import minimize
    from scipy.special import expit

    x = np.asarray(scores, dtype=float)
    y = np.asarray(labels, dtype=float)
    base = max(1e-4, min(1.0 - 1e-4, float(y.mean())))
    start = np.asarray([1.0, math.log(base / (1.0 - base))], dtype=float)
    bounds = [(1e-6, None), (None, None)]

    def loss_and_grad(vector: "np.ndarray") -> Tuple[float, "np.ndarray"]:
        slope, intercept = float(vector[0]), float(vector[1])
        logits = intercept + slope * x
        loss = float(
            np.mean(np.logaddexp(0.0, logits) - y * logits)
            + 1e-4 * slope * slope
        )
        errors = expit(logits) - y
        grad_slope = float(np.mean(errors * x)) + 2e-4 * slope
        grad_intercept = float(np.mean(errors))
        return loss, np.asarray([grad_slope, grad_intercept])

    result = minimize(
        loss_and_grad,
        start,
        jac=True,
        method="L-BFGS-B",
        bounds=bounds,
        options={"maxiter": 400},
    )
    if not result.success and result.status not in (0, 1):
        return CalibrationCurve()
    return CalibrationCurve(
        fitted=True,
        slope=float(result.x[0]),
        intercept=float(result.x[1]),
    )


def _score_with_weights(
    evidence: Mapping[str, float],
    weights: Mapping[str, float],
) -> Optional[float]:
    numerator = 0.0
    denominator = 0.0
    for name, weight in weights.items():
        value = evidence.get(name)
        if weight <= 0 or value is None:
            continue
        numerator += weight * float(value)
        denominator += weight
    if denominator <= 0:
        return None
    return numerator / denominator


def prepare_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    caps: EvidenceCaps,
) -> List[Dict[str, Any]]:
    """Attach the engine-shaped score inputs to every parquet row once."""
    prepared: List[Dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["_family"] = family_for(row)
        item["_direction"] = direction_for(row)
        item["_evidence"] = row_evidence(row, caps)
        prepared.append(item)
    return prepared


def fit_weights(
    discovery_rows: Sequence[Mapping[str, Any]],
    *,
    caps: EvidenceCaps,
    min_family_rows: int = 120,
    l2: float = 0.05,
    pooled: bool = False,
) -> Dict[str, Dict[str, float]]:
    """Fit non-negative evidence weights per event family on discovery only."""
    prepared = [
        row
        for row in prepare_rows(discovery_rows, caps=caps)
        if row.get("outcome") in ("win", "loss")
    ]
    pooled_matrix = [
        [float(row["_evidence"].get(name, 0.0)) for name in EVIDENCE_NAMES]
        for row in prepared
    ]
    pooled_labels = [1 if row.get("outcome") == "win" else 0 for row in prepared]
    pooled = _fit_nonnegative_logistic(pooled_matrix, pooled_labels, l2=l2)
    if pooled is None:
        uniform = 1.0 / len(EVIDENCE_NAMES)
        pooled_weights = {name: uniform for name in EVIDENCE_NAMES}
    else:
        pooled_weights = _normalise_weights_vector(pooled[0])

    families: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for row in prepared:
        families[str(row["_family"])].append(row)
    output: Dict[str, Dict[str, float]] = {}
    for family, rows in sorted(families.items()):
        labels = [1 if row.get("outcome") == "win" else 0 for row in rows]
        if pooled or len(rows) < min_family_rows or len(set(labels)) < 2:
            output[family] = dict(pooled_weights)
            continue
        matrix = [
            [float(row["_evidence"].get(name, 0.0)) for name in EVIDENCE_NAMES]
            for row in rows
        ]
        fitted = _fit_nonnegative_logistic(matrix, labels, l2=l2)
        if fitted is None:
            output[family] = dict(pooled_weights)
        else:
            output[family] = _normalise_weights_vector(fitted[0])
    return output


def _normalise_weights_vector(coefficients: Sequence[float]) -> Dict[str, float]:
    positive = [max(0.0, float(value)) for value in coefficients]
    total = sum(positive)
    if total <= 1e-12:
        positive = [1.0] * len(positive)
        total = float(len(positive))
    return {
        name: round(value / total, 8)
        for name, value in zip(EVIDENCE_NAMES, positive)
    }


def weights_from_family_map(
    family_weights: Mapping[str, Mapping[str, float]],
) -> Dict[str, Dict[str, Dict[str, float]]]:
    """Convert ``event:reading -> {evidence: weight}`` to calibration shape."""
    nested: Dict[str, Dict[str, Dict[str, float]]] = {}
    for family, weights in sorted(family_weights.items()):
        raw_event, reading = family.split(":", 1)
        event_map = nested.setdefault(raw_event, {})
        # Keep every evidence name explicit so a pinned profile overrides
        # scoring.json base weights to zero instead of inheriting them.
        event_map[reading] = {
            name: round(float(weights.get(name, 0.0)), 8)
            for name in EVIDENCE_NAMES
        }
    return nested


def _wilson(wins: int, n: int, z: float = 1.96) -> Tuple[Optional[float], Optional[float]]:
    if n <= 0:
        return None, None
    p = wins / n
    denominator = 1.0 + z * z / n
    center = (p + z * z / (2.0 * n)) / denominator
    margin = (
        z * math.sqrt((p * (1.0 - p) + z * z / (4.0 * n)) / n) / denominator
    )
    return max(0.0, center - margin), min(1.0, center + margin)


def derive_bands(
    prepared_discovery: Sequence[Mapping[str, Any]],
    curve: CalibrationCurve,
    *,
    payout: float = PAYOUT,
    min_support: int = 200,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Derive band thresholds from discovery Wilson bounds at payout 0.86."""
    breakeven = 1.0 / (1.0 + payout)
    scored: List[Tuple[float, int]] = []
    for row in prepared_discovery:
        score = row.get("_score")
        if score is None or row.get("outcome") not in ("win", "loss"):
            continue
        probability, _ = curve.probability(float(score))
        scored.append((probability, 1 if row.get("outcome") == "win" else 0))
    scored.sort(key=lambda item: item[0], reverse=True)

    def find_threshold(
        lower_margin: float, support: int
    ) -> Optional[Dict[str, Any]]:
        if not scored:
            return None
        # Walk upward through unique probability candidates. For each p, the
        # selected set is all discovery rows with predicted probability >= p.
        candidates = sorted(
            {round(probability, 4) for probability, _ in scored if probability >= breakeven}
        )
        for threshold in candidates:
            selected = [
                label for probability, label in scored if probability >= threshold
            ]
            if len(selected) < support:
                continue
            wins = sum(selected)
            low, high = _wilson(wins, len(selected))
            if low is not None and low >= breakeven + lower_margin:
                return {
                    "threshold": round(float(threshold), 6),
                    "n": len(selected),
                    "wins": wins,
                    "win_rate": round(wins / len(selected), 6),
                    "wilson_low": round(float(low), 6),
                    "wilson_high": round(float(high), 6),
                }
        return None

    moderate = find_threshold(0.0, min_support)
    high = find_threshold(0.02, max(50, min_support // 2))
    edge_moderate_min = (
        float(moderate["threshold"]) if moderate is not None else 1.0
    )
    edge_high_min = float(high["threshold"]) if high is not None else 1.0
    if high is not None and edge_high_min < edge_moderate_min:
        edge_high_min = edge_moderate_min
    bands = [
        {
            "id": "below_breakeven",
            "min_probability": 0.0,
            "cap": 1.0,
            "admission": "deny",
        },
        {
            "id": "edge_low",
            "min_probability": round(breakeven, 6),
            "cap": 1.0,
            "admission": "allow_fixed",
        },
        {
            "id": "edge_moderate",
            "min_probability": round(edge_moderate_min, 6),
            "cap": 1.5 if moderate is not None else 1.0,
            "admission": "allow",
        },
        {
            "id": "edge_high",
            "min_probability": round(edge_high_min, 6),
            "cap": 2.0 if high is not None else 1.0,
            "admission": "allow",
        },
    ]
    derivation = {
        "payout": payout,
        "breakeven": round(breakeven, 6),
        "source_split": "discovery",
        "source_provenance": "synthetic_5s",
        "min_support": min_support,
        "edge_low": {
            "basis": "payout_breakeven_formula",
            "threshold": round(breakeven, 6),
        },
        "edge_moderate": (
            {"basis": "discovery_wilson_lower_ge_breakeven", **moderate}
            if moderate is not None
            else {
                "basis": "no_discovery_bin_cleared_breakeven_lower_bound",
                "threshold": 1.0,
                "cap": 1.0,
            }
        ),
        "edge_high": (
            {"basis": "discovery_wilson_lower_ge_breakeven_plus_0.02", **high}
            if high is not None
            else {
                "basis": "no_discovery_bin_cleared_stricter_lower_bound",
                "threshold": 1.0,
                "cap": 1.0,
            }
        ),
    }
    return bands, derivation


def _score_floor_for_probability(
    curve: CalibrationCurve, probability: float
) -> float:
    if not curve.fitted or probability >= 1.0:
        return 1.0
    p = max(1e-9, min(1.0 - 1e-9, float(probability)))
    logit = math.log(p / (1.0 - p))
    slope = float(curve.slope)
    if slope <= 0:
        return 1.0
    return max(0.0, min(1.0, (logit - float(curve.intercept)) / slope))


def derive_decision_settings(
    curve: CalibrationCurve, bands: Sequence[Mapping[str, Any]]
) -> Dict[str, Any]:
    by_id = {str(band["id"]): band for band in bands}
    levels = {}
    for level, band_id in ((1, "edge_moderate"), (2, "edge_high"), (3, "edge_high")):
        threshold = float(by_id[band_id]["min_probability"])
        levels[level] = round(_score_floor_for_probability(curve, threshold), 6)
    # A manual candidate is admitted by the probability band; the score floor
    # stays aligned to the fitted curve so score and probability never disagree.
    levels[1] = round(
        _score_floor_for_probability(
            curve, float(by_id["edge_low"]["min_probability"])
        ),
        6,
    )
    levels[2] = round(
        _score_floor_for_probability(
            curve, float(by_id["edge_moderate"]["min_probability"])
        ),
        6,
    )
    levels[3] = round(
        _score_floor_for_probability(
            curve, float(by_id["edge_high"]["min_probability"])
        ),
        6,
    )
    return {
        "min_score_by_level": {str(level): value for level, value in levels.items()},
        "min_probability_by_level": {
            "1": round(float(by_id["edge_low"]["min_probability"]), 6),
            "2": round(float(by_id["edge_moderate"]["min_probability"]), 6),
            "3": round(float(by_id["edge_high"]["min_probability"]), 6),
        },
    }


def derive_condition_policy(
    prepared_discovery: Sequence[Mapping[str, Any]],
    curve: CalibrationCurve,
    decision_derived: Mapping[str, Any],
    *,
    payout: float = PAYOUT,
    min_support: int = 200,
    max_drawdown_budget: float = 15.0,
    max_losing_streak_budget: int = 5,
    shadow_confidence: float = 0.80,
    min_shadow_trades: int = 8,
    include_score: bool = True,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Build the static condition-risk envelope from discovery outcomes only."""
    breakeven = 1.0 / (1.0 + payout)
    grouped: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for row in prepared_discovery:
        if row.get("outcome") not in ("win", "loss"):
            continue
        facts = condition_facts(row)
        for key in condition_candidate_keys(facts):
            grouped[key].append(row)
    conditions: Dict[str, Any] = {}
    metrics_table: Dict[str, Any] = {}
    for key in sorted(grouped):
        rows = sorted(
            grouped[key],
            key=lambda row: (float(row.get("timestamp") or 0.0), str(row.get("_family") or "")),
        )
        wins = sum(1 for row in rows if row.get("outcome") == "win")
        losses = len(rows) - wins
        decided = wins + losses
        if decided < int(min_support):
            continue
        win_rate = wins / decided
        ev = win_rate * payout - (1.0 - win_rate)
        low, high = _wilson(wins, decided)
        pnl = 0.0
        peak = 0.0
        max_dd = 0.0
        streak = 0
        max_streak = 0
        for row in rows:
            if row.get("outcome") == "win":
                pnl += payout
                streak = 0
            else:
                pnl -= 1.0
                streak += 1
                max_streak = max(max_streak, streak)
            peak = max(peak, pnl)
            max_dd = min(max_dd, pnl - peak)
        low_value = float(low) if low is not None else 0.0
        high_value = float(high) if high is not None else 1.0
        if win_rate <= breakeven + 1e-12 or high_value < breakeven:
            action = "wait"
        elif low_value < breakeven:
            action = "cautious"
        else:
            action = "allow"
        observed_dd = abs(float(max_dd))
        dd_threshold = max(
            2.0, min(float(max_drawdown_budget), float(math.ceil(observed_dd)))
        )
        streak_threshold = max(
            2, min(int(max_losing_streak_budget), int(max_streak))
        )
        policy: Dict[str, Any] = {
            "action": action,
            "derivation": {
                "source_split": "discovery",
                "source_provenance": "synthetic_5s",
                "decided": decided,
                "wins": wins,
                "losses": losses,
                "win_rate": round(win_rate, 6),
                "ev": round(ev, 6),
                "wilson_low": round(low_value, 6),
                "wilson_high": round(high_value, 6),
                "observed_max_drawdown_usd": round(observed_dd, 6),
                "observed_max_losing_streak": int(max_streak),
                "breakeven": round(breakeven, 6),
            },
        }
        if action in ("allow", "cautious"):
            policy["max_drawdown_usd"] = round(float(dd_threshold), 6)
            policy["max_losing_streak"] = int(streak_threshold)
            policy["allow_martingale"] = bool(action == "allow")
            if action == "cautious":
                cautious_probability = min(0.99, round(breakeven + 0.01, 6))
                policy["min_probability"] = cautious_probability
                if include_score:
                    policy["min_score"] = round(
                        _score_floor_for_probability(curve, cautious_probability), 6
                    )
                else:
                    policy["min_expected_value"] = round(
                        cautious_probability * (1.0 + payout) - 1.0, 6
                    )
                policy["cooldown_multiplier"] = 2.0
            else:
                policy["cooldown_multiplier"] = 1.0
        else:
            policy["allow_martingale"] = False
            policy["cooldown_multiplier"] = 1.0
        conditions[key] = policy
        metrics_table[key] = dict(policy["derivation"])
    payload: Dict[str, Any] = {
        "schema_version": "1.0.0",
        "taxonomy": {
            "levels": [list(level) for level in (
                ("volatility.state",),
                ("volatility.state", "auction_state.label"),
                ("volatility.state", "auction_state.label", "walk_relation"),
            )],
            "fallback": "deepest_supported_parent",
        },
        "default": {"action": "allow"},
        "conditions": conditions,
        "state_rules": {
            "breach_action": "wait",
            "reset": ["condition_change", "utc_day_rollover"],
            "shadow_recovery": {
                "prior_alpha": 1.0,
                "prior_beta": 1.0,
                "confidence": float(shadow_confidence),
                "min_shadow_trades": int(min_shadow_trades),
                "breakeven": round(breakeven, 6),
            },
        },
        "risk_budget": {
            "max_drawdown_usd": float(max_drawdown_budget),
            "max_losing_streak": int(max_losing_streak_budget),
            "shadow_confidence": float(shadow_confidence),
            "min_shadow_trades": int(min_shadow_trades),
            "min_discovery_support": int(min_support),
        },
        "derivation": {
            "source_split": "discovery",
            "source_provenance": "synthetic_5s",
            "payout": payout,
            "breakeven": round(breakeven, 6),
            "conditions": metrics_table,
            "action_counts": dict(
                Counter(policy["action"] for policy in conditions.values())
            ),
        },
    }
    return payload, metrics_table


# ---------------------------------------------------------------------------
# Gate + placement + statistics


def _gate_failures(row: Mapping[str, Any], gate: Mapping[str, Any]) -> List[str]:
    if not gate.get("enabled", False):
        return []
    failures: List[str] = []
    auction = row.get("auction_state.label")
    if auction in (gate.get("veto_auction_states") or ()):
        failures.append(f"auction_state_{auction}")
    volatility = row.get("volatility.state")
    if volatility in (gate.get("veto_volatility_states") or ()):
        failures.append(f"volatility_{volatility}")
    structure = row.get("structure.short_term")
    if structure in (gate.get("veto_short_term_structures") or ()):
        failures.append(f"structure_{structure}")
    walk_available = bool(_bool(row.get("tick_walk_180s.available")))
    if gate.get("require_180s_walk") and not walk_available:
        failures.append("missing_180s_walk")
    if (
        gate.get("veto_against_180s_trend")
        and walk_available
        and bool(_bool(row.get("tick_walk_180s.against_side")))
    ):
        failures.append("against_180s_trend")
    return failures


def _stats(trades: Sequence[Mapping[str, Any]], total_rows: int, payout: float) -> Dict[str, Any]:
    decided = [trade for trade in trades if trade.get("outcome") in ("win", "loss")]
    wins = sum(1 for trade in decided if trade.get("outcome") == "win")
    losses = len(decided) - wins
    draws = sum(1 for trade in trades if trade.get("outcome") == "draw")
    win_rate = wins / len(decided) if decided else None
    ev = (win_rate * payout - (1.0 - win_rate)) if win_rate is not None else None
    low, high = _wilson(wins, len(decided))
    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    streak = 0
    max_streak = 0
    for trade in decided:
        if trade.get("outcome") == "win":
            equity += payout
            streak = 0
        else:
            equity -= 1.0
            streak += 1
            max_streak = max(max_streak, streak)
        peak = max(peak, equity)
        max_dd = min(max_dd, equity - peak)
    by_day: Dict[str, Dict[str, Any]] = {}
    by_family: Dict[str, Dict[str, Any]] = {}
    by_band: Dict[str, Dict[str, Any]] = {}
    for trade in decided:
        for bucket, key in (
            (by_day, str(trade.get("day") or "unknown")),
            (by_family, str(trade.get("family") or "unknown")),
            (by_band, str(trade.get("band") or "unknown")),
        ):
            entry = bucket.setdefault(key, {"n": 0, "wins": 0})
            entry["n"] += 1
            if trade.get("outcome") == "win":
                entry["wins"] += 1
    def _finish(bucket: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        result = {}
        for key, entry in sorted(bucket.items()):
            n = entry["n"]
            rate = entry["wins"] / n if n else None
            result[key] = {
                "n": n,
                "wins": entry["wins"],
                "win_rate": None if rate is None else round(rate, 6),
                "ev": None if rate is None else round(rate * payout - (1.0 - rate), 6),
            }
        return result

    return {
        "total_rows": total_rows,
        "trades": len(trades),
        "decided": len(decided),
        "wins": wins,
        "losses": losses,
        "draws": draws,
        "coverage": round(len(trades) / total_rows, 6) if total_rows else 0.0,
        "win_rate": None if win_rate is None else round(win_rate, 6),
        "ev": None if ev is None else round(ev, 6),
        "wilson_low": None if low is None else round(low, 6),
        "wilson_high": None if high is None else round(high, 6),
        "net_at_1": round(equity, 6),
        "max_drawdown": round(max_dd, 6),
        "max_losing_streak": max_streak,
        "by_day": _finish(by_day),
        "by_family": _finish(by_family),
        "by_band": _finish(by_band),
    }


def normalize_family_weights(
    weights: Mapping[Any, Any],
) -> Dict[str, Mapping[str, float]]:
    """Accept either ``event:reading`` weights or calibration nested weights."""
    if any(":" in str(key) for key in weights):
        return {
            str(key): dict(value)
            for key, value in weights.items()
            if isinstance(value, Mapping)
        }
    flat: Dict[str, Mapping[str, float]] = {}
    for event_id, readings in weights.items():
        if not isinstance(readings, Mapping):
            continue
        for reading, evidence in readings.items():
            if isinstance(evidence, Mapping):
                flat[f"{event_id}:{reading}"] = dict(evidence)
    return flat


def simulate_profile(
    rows: Sequence[Mapping[str, Any]],
    *,
    weights: Mapping[str, Any],
    curve: CalibrationCurve,
    bands: Sequence[Mapping[str, Any]],
    gate: Mapping[str, Any],
    cooldown_seconds: float,
    allowed_families: Sequence[str],
    score_floor: float,
    payout: float = PAYOUT,
    condition_risk: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Apply admission gates, condition risk, and one-open-trade sequencing."""
    family_weights = normalize_family_weights(weights)
    allowed = set(allowed_families) if allowed_families else None
    condition_risk = dict(condition_risk or {})
    by_asset: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        by_asset[str(row.get("asset") or "unknown")].append(row)
    placed: List[Dict[str, Any]] = []
    condition_stats: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {
            "candidates": 0,
            "policy_wait": 0,
            "cautious": 0,
            "waiting": 0,
            "shadow_trades": 0,
            "shadow_wins": 0,
        }
    )
    for asset, asset_rows in sorted(by_asset.items()):
        ordered = sorted(
            asset_rows,
            key=lambda row: (float(row.get("timestamp") or 0.0), str(row.get("_family") or "")),
        )
        last_entry: Optional[float] = None
        last_key: Dict[Tuple[int, str], float] = {}
        condition_state = new_condition_state()
        pending_shadow: deque = deque()
        pending_realized: deque = deque()

        def _process_due(timestamp: float) -> None:
            while pending_shadow and float(pending_shadow[0]["expiry"]) <= timestamp:
                pending = pending_shadow.popleft()
                entry = condition_entry(condition_state, pending["key"])
                record_shadow_outcome(entry, pending["outcome"])
                bucket = condition_stats[pending["key"]]
                bucket["shadow_trades"] += 1
                if pending["outcome"] == "win":
                    bucket["shadow_wins"] += 1
            while pending_realized and float(pending_realized[0]["expiry"]) <= timestamp:
                pending = pending_realized.popleft()
                entry = condition_entry(condition_state, pending["key"])
                record_realized_outcome(
                    entry,
                    pending["outcome"],
                    pending["profit"],
                    timestamp=timestamp,
                    policy=pending["policy"],
                )

        for row in ordered:
            timestamp = float(row.get("timestamp") or 0.0)
            roll_condition_day(condition_state, timestamp)
            _process_due(timestamp)
            outcome = row.get("outcome")
            resolved: Dict[str, Any]
            if condition_risk:
                resolved = resolve_condition(row, condition_risk)
            else:
                resolved = {
                    "key": "default",
                    "facts": {},
                    "action": "allow",
                    "policy": {},
                    "matched": False,
                }
            condition_key = str(resolved.get("key") or "default")
            policy = resolved.get("policy") if isinstance(resolved.get("policy"), Mapping) else {}
            action = str(resolved.get("action") or "allow")
            entry = condition_entry(condition_state, condition_key)
            waiting, wait_reason, _ = condition_wait_status(
                entry, resolved, condition_risk
            )
            condition_stats[condition_key]["candidates"] += 1
            if action == "cautious":
                condition_stats[condition_key]["cautious"] += 1
            if action == "wait":
                condition_stats[condition_key]["policy_wait"] += 1
            if waiting:
                condition_stats[condition_key]["waiting"] += 1
                if outcome in ("win", "loss"):
                    pending_shadow.append(
                        {
                            "expiry": timestamp + 60.0,
                            "key": condition_key,
                            "outcome": outcome,
                        }
                    )
                continue
            family = str(row.get("_family") or "")
            if allowed is not None and family not in allowed:
                continue
            evidence = row.get("_evidence") or {}
            score = _score_with_weights(evidence, family_weights.get(family, {}))
            if score is None or score < score_floor:
                continue
            probability, _ = curve.probability(score)
            if action == "cautious":
                min_score = _num(policy.get("min_score"))
                min_prob = _num(policy.get("min_probability"))
                if min_score is not None and score < min_score:
                    continue
                if min_prob is not None and probability < min_prob:
                    continue
            band = classify_probability_band(probability, bands)
            if band is None or str(band.get("admission") or "deny") == "deny":
                continue
            if _gate_failures(row, gate):
                continue
            if last_entry is not None and timestamp - last_entry < 60.0:
                continue
            key = (int(row.get("event_id") or 0), str(row.get("reading") or ""))
            previous_key = last_key.get(key)
            effective_cooldown = float(cooldown_seconds)
            if action == "cautious":
                effective_cooldown *= max(
                    0.0, float(policy.get("cooldown_multiplier", 1.0) or 1.0)
                )
            if (
                previous_key is not None
                and timestamp - previous_key < effective_cooldown
            ):
                continue
            last_entry = timestamp
            last_key[key] = timestamp
            placed.append(
                {
                    "asset": asset,
                    "timestamp": timestamp,
                    "day": str(row.get("day") or ""),
                    "family": family,
                    "event_id": int(row.get("event_id") or 0),
                    "reading": str(row.get("reading") or ""),
                    "direction": str(row.get("direction") or ""),
                    "outcome": outcome,
                    "score": round(float(score), 6),
                    "probability": round(float(probability), 6),
                    "band": str(band.get("id") or ""),
                    "cap": float(band.get("cap") or 1.0),
                    "condition_key": condition_key,
                    "condition_action": action,
                }
            )
            if outcome in ("win", "loss", "draw"):
                profit = (
                    payout
                    if outcome == "win"
                    else -1.0
                    if outcome == "loss"
                    else 0.0
                )
                pending_realized.append(
                    {
                        "expiry": timestamp + 60.0,
                        "key": condition_key,
                        "outcome": outcome,
                        "profit": profit,
                        "policy": policy,
                    }
                )
    stats = _stats(placed, len(rows), payout)
    stats["trades_detail"] = placed
    stats["conditions"] = dict(sorted(condition_stats.items()))
    return stats


def reliability_table(
    rows: Sequence[Mapping[str, Any]],
    *,
    weights: Mapping[str, Any],
    curve: CalibrationCurve,
    buckets: int = 10,
) -> List[Dict[str, Any]]:
    family_weights = normalize_family_weights(weights)
    scored: List[Tuple[float, float, int]] = []
    for row in rows:
        if row.get("outcome") not in ("win", "loss"):
            continue
        score = _score_with_weights(
            row.get("_evidence") or {},
            family_weights.get(str(row.get("_family") or ""), {}),
        )
        if score is None:
            continue
        probability, _ = curve.probability(score)
        scored.append(
            (score, probability, 1 if row.get("outcome") == "win" else 0)
        )
    if not scored:
        return []
    scored.sort(key=lambda item: item[0])
    output = []
    for index in range(buckets):
        start = int(round(index * len(scored) / buckets))
        end = int(round((index + 1) * len(scored) / buckets))
        chunk = scored[start:end]
        if not chunk:
            continue
        mean_pred = sum(item[1] for item in chunk) / len(chunk)
        actual = sum(item[2] for item in chunk) / len(chunk)
        output.append(
            {
                "decile": index + 1,
                "n": len(chunk),
                "score_min": round(chunk[0][0], 6),
                "score_max": round(chunk[-1][0], 6),
                "predicted": round(mean_pred, 6),
                "actual": round(actual, 6),
                "ev": round(actual * PAYOUT - (1.0 - actual), 6),
            }
        )
    return output


def _auc(labels: Sequence[int], scores: Sequence[float]) -> Optional[float]:
    positives = [score for label, score in zip(labels, scores) if label == 1]
    negatives = [score for label, score in zip(labels, scores) if label == 0]
    if not positives or not negatives:
        return None
    wins = 0.0
    for positive in positives:
        for negative in negatives:
            if positive > negative:
                wins += 1.0
            elif positive == negative:
                wins += 0.5
    return wins / (len(positives) * len(negatives))


def brier(labels: Sequence[int], probabilities: Sequence[float]) -> Optional[float]:
    if not labels:
        return None
    return sum((p - y) ** 2 for p, y in zip(probabilities, labels)) / len(labels)


# ---------------------------------------------------------------------------
# Profile search and materialisation


PROFILE_ID = "balanced"
PROFILE_DESCRIPTION = (
    "Static data-fitted gold manual profile covering all ten event families "
    "with a condition-aware risk envelope (allow/cautious/wait)."
)

GATE_GRID = (
    {
        "enabled": True,
        "veto_auction_states": ["unclear"],
        "veto_volatility_states": [],
        "veto_short_term_structures": [],
        "veto_against_180s_trend": False,
        "require_180s_walk": False,
    },
    {
        "enabled": True,
        "veto_auction_states": ["unclear"],
        "veto_volatility_states": ["dead"],
        "veto_short_term_structures": [],
        "veto_against_180s_trend": False,
        "require_180s_walk": True,
    },
    {
        "enabled": True,
        "veto_auction_states": ["unclear", "trend"],
        "veto_volatility_states": ["dead"],
        "veto_short_term_structures": [],
        "veto_against_180s_trend": True,
        "require_180s_walk": True,
    },
    {
        "enabled": True,
        "veto_auction_states": ["unclear"],
        "veto_volatility_states": ["dead"],
        "veto_short_term_structures": [],
        "veto_against_180s_trend": True,
        "require_180s_walk": True,
    },
)
COOLDOWN_GRID = (45.0, 60.0, 75.0)


def profile_path_for(asset: str, profile_id: str = PROFILE_ID) -> Path:
    return MANUAL_CONFIG_ROOT / str(asset) / f"{profile_id}.json"


def fit_profiles(
    parquet_path: Path = DEFAULT_PARQUET,
    *,
    payout: float = PAYOUT,
    write: bool = True,
) -> Dict[str, Any]:
    import pandas as pd

    frame = pd.read_parquet(parquet_path)
    records = frame.to_dict("records")
    discovery = [row for row in records if row.get("split") == "discovery"]
    holdout = [row for row in records if row.get("split") == "holdout"]
    live = [row for row in records if row.get("split") == "live_validation"]
    if not discovery:
        raise ValueError("parquet has no discovery rows")

    caps = derive_caps(discovery)
    family_weights = fit_weights(discovery, caps=caps)
    weights_nested = weights_from_family_map(family_weights)
    prepared_discovery = prepare_rows(discovery, caps=caps)
    prepared_holdout = prepare_rows(holdout, caps=caps)
    prepared_live = prepare_rows(live, caps=caps)

    scored_discovery: List[Tuple[float, int]] = []
    for row in prepared_discovery:
        if row.get("outcome") not in ("win", "loss"):
            continue
        score = _score_with_weights(
            row["_evidence"], family_weights.get(str(row["_family"]), {})
        )
        if score is None:
            continue
        row["_score"] = score
        scored_discovery.append((score, 1 if row.get("outcome") == "win" else 0))
    curve = _fit_curve(
        [item[0] for item in scored_discovery],
        [item[1] for item in scored_discovery],
    )
    bands, band_derivation = derive_bands(
        prepared_discovery, curve, payout=payout
    )
    decision_derived = derive_decision_settings(curve, bands)
    condition_risk, condition_metrics = derive_condition_policy(
        prepared_discovery,
        curve,
        decision_derived,
        payout=payout,
    )
    all_families = sorted(family_weights)
    score_floor = float(decision_derived["min_score_by_level"]["1"])
    asset = str(discovery[0].get("asset") or "XAUUSD_op")
    results: Dict[str, Any] = {
        "asset": asset,
        "profile_id": PROFILE_ID,
        "parquet": str(parquet_path),
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "payout": payout,
        "breakeven": round(1.0 / (1.0 + payout), 6),
        "splits": {
            "discovery": len(discovery),
            "holdout": len(holdout),
            "live_validation": len(live),
        },
        "caps": asdict(caps),
        "family_weights": family_weights,
        "curve": {
            "fitted": curve.fitted,
            "slope": curve.slope,
            "intercept": curve.intercept,
        },
        "bands": bands,
        "band_derivation": band_derivation,
        "decision": decision_derived,
        "families": all_families,
        "condition_risk": condition_risk,
        "condition_metrics": condition_metrics,
        "condition_action_counts": dict(
            Counter(
                policy.get("action", "allow")
                for policy in (condition_risk.get("conditions") or {}).values()
            )
        ),
        "profiles": {},
    }

    # Search the small static gate/cooldown grid on discovery only, with the
    # condition envelope active in the placement simulation.
    search: List[Dict[str, Any]] = []
    best: Optional[
        Tuple[Tuple[float, float, int], Mapping[str, Any], float, Dict[str, Any]]
    ] = None
    for gate in GATE_GRID:
        for cooldown in COOLDOWN_GRID:
            stats = simulate_profile(
                prepared_discovery,
                weights=family_weights,
                curve=curve,
                bands=bands,
                gate=gate,
                cooldown_seconds=cooldown,
                allowed_families=(),
                score_floor=score_floor,
                payout=payout,
                condition_risk=condition_risk,
            )
            decided = int(stats.get("decided") or 0)
            low = stats.get("wilson_low")
            ev_lower = (
                float(low) * payout - (1.0 - float(low))
                if low is not None
                else -9.0
            )
            entry = {
                "gate": gate,
                "cooldown_seconds": cooldown,
                "trades": stats.get("trades"),
                "decided": decided,
                "win_rate": stats.get("win_rate"),
                "ev": stats.get("ev"),
                "wilson_low": low,
                "ev_lower": round(ev_lower, 6) if low is not None else None,
                "max_drawdown": stats.get("max_drawdown"),
            }
            search.append(entry)
            if decided >= 20:
                key = (ev_lower, float(stats.get("ev") or -9.0), decided)
            else:
                key = (-99.0 + decided / 10000.0, float(stats.get("ev") or -9.0), decided)
            if best is None or key > best[0]:
                best = (key, gate, cooldown, stats)
    assert best is not None
    _, best_gate, best_cooldown, _ = best
    profile_gate = {
        "enabled": True,
        "veto_auction_states": list(best_gate["veto_auction_states"]),
        "veto_volatility_states": list(best_gate["veto_volatility_states"]),
        "veto_short_term_structures": list(best_gate["veto_short_term_structures"]),
        "veto_against_180s_trend": bool(best_gate["veto_against_180s_trend"]),
        "require_180s_walk": bool(best_gate["require_180s_walk"]),
    }
    split_stats: Dict[str, Any] = {}
    for split_name, prepared in (
        ("discovery", prepared_discovery),
        ("holdout", prepared_holdout),
        ("live_validation", prepared_live),
    ):
        stats = simulate_profile(
            prepared,
            weights=family_weights,
            curve=curve,
            bands=bands,
            gate=profile_gate,
            cooldown_seconds=best_cooldown,
            allowed_families=(),
            score_floor=score_floor,
            payout=payout,
            condition_risk=condition_risk,
        )
        split_stats[split_name] = stats
    hold = split_stats["holdout"]
    live_stats = split_stats["live_validation"]
    breakeven = 1.0 / (1.0 + payout)
    hold_low = hold.get("wilson_low")
    hold_ok = (
        hold.get("decided", 0) >= 20
        and hold_low is not None
        and float(hold_low) > breakeven
    )
    live_ok = (
        live_stats.get("decided", 0) > 0
        and float(live_stats.get("ev") or -9.0) >= 0.0
    )
    promoted = bool(hold_ok and live_ok)
    profile_record = {
        "description": PROFILE_DESCRIPTION,
        "allowed_families": [],
        "gate": profile_gate,
        "cooldown_seconds": float(best_cooldown),
        "search_selected": next(
            item
            for item in search
            if item["gate"] == best_gate
            and item["cooldown_seconds"] == best_cooldown
        ),
        "search_candidates": len(search),
        "condition_action_counts": results["condition_action_counts"],
        "splits": {
            key: {k: v for k, v in value.items() if k != "trades_detail"}
            for key, value in split_stats.items()
        },
        "promotion": {
            "status": "promoted" if promoted else "experimental",
            "holdout_wilson_lower_gt_breakeven": bool(hold_ok),
            "live_validation_decided": live_stats.get("decided", 0),
            "live_validation_ev": live_stats.get("ev"),
            "live_validation_nonnegative": bool(live_ok),
            "rule": "holdout Wilson lower > breakeven AND live validation EV >= 0",
        },
    }
    results["profiles"][PROFILE_ID] = profile_record
    out_path = profile_path_for(asset, PROFILE_ID)
    if write:
        scoring = json.loads(
            (MANUAL_CONFIG_ROOT / "scoring.json").read_text(encoding="utf-8")
        )
        profile_payload = {
            "profile_id": PROFILE_ID,
            "mode": "manual",
            "payout_floor": round(float(payout), 6),
            "expiry_seconds": 60,
            "signal_valid_for_seconds": 8,
            "min_delta_pips": 0.0,
            "detector": scoring.get("detector", {}),
            "decision": {
                **dict(scoring.get("decision") or {}),
                **decision_derived,
            },
            "evidence_caps": asdict(caps),
            "weights": weights_nested,
            "calibration": {
                "fitted": curve.fitted,
                "slope": curve.slope,
                "intercept": curve.intercept,
            },
            "signal_cooldown_seconds": float(best_cooldown),
            "reentry_chain": "none",
            "context_card": {
                "gate": profile_gate,
            },
            "allowed_families": [],
            "probability_bands": bands,
            "band_derivation": band_derivation,
            "condition_risk": condition_risk,
            "fit_metadata": {
                "asset": asset,
                "profile_id": PROFILE_ID,
                "source_parquet": str(parquet_path),
                "source_split": "discovery",
                "provenance": "synthetic_5s",
                "discovery_rows": len(discovery),
                "holdout_rows": len(holdout),
                "live_validation_rows": len(live),
                "payout": payout,
                "breakeven": round(1.0 / (1.0 + payout), 6),
                "condition_action_counts": results["condition_action_counts"],
                "condition_risk_scenarios": len(condition_metrics),
                "promotion": profile_record["promotion"],
            },
        }
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(profile_payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    results["reliability"] = {
        "holdout": reliability_table(
            prepared_holdout, weights=family_weights, curve=curve
        ),
        "live_validation": reliability_table(
            prepared_live, weights=family_weights, curve=curve
        ),
    }
    diagnostics: Dict[str, Any] = {}
    for split_name, prepared in (
        ("discovery", prepared_discovery),
        ("holdout", prepared_holdout),
        ("live_validation", prepared_live),
    ):
        labels: List[int] = []
        probs: List[float] = []
        for row in prepared:
            if row.get("outcome") not in ("win", "loss"):
                continue
            score = _score_with_weights(
                row["_evidence"], family_weights.get(str(row["_family"]), {})
            )
            if score is None:
                continue
            probability, _ = curve.probability(score)
            labels.append(1 if row.get("outcome") == "win" else 0)
            probs.append(probability)
        diagnostics[split_name] = {
            "n": len(labels),
            "actual_win_rate": round(sum(labels) / len(labels), 6) if labels else None,
            "mean_predicted": round(sum(probs) / len(probs), 6) if probs else None,
            "brier": None if not probs else round(float(brier(labels, probs)), 6),
            "auc": None if not probs else round(float(_auc(labels, probs)), 6),
        }
    results["diagnostics"] = diagnostics
    if write:
        results["written_profiles"] = {PROFILE_ID: str(out_path)}
        report_dir = ANALYSIS_ROOT / asset
        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / "profile_fit.json").write_text(
            json.dumps(results, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        (report_dir / "profile_fit.md").write_text(
            render_fit_markdown(results), encoding="utf-8"
        )
    return results


RISK_CONFIG_ROOT = ROOT / "config" / "risk"


def risk_profile_path_for(asset: str, profile_id: str = "risk-v1") -> Path:
    return RISK_CONFIG_ROOT / str(asset) / f"{profile_id}.json"


def fit_trained_risk_profiles(
    *,
    assets: Optional[Sequence[str]] = None,
    payout: float = PAYOUT,
    write: bool = True,
    min_support: int = 200,
) -> Dict[str, Any]:
    """Derive pinned condition-risk profiles for trained asset lanes.

    The policy is derived from discovery candidate outcomes for the asset and
    uses trained-style cautious floors (probability + expected value) rather
    than the manual score curve. Package-specific out-of-sample refinement is
    recorded in the report metadata for v5 promotion work.
    """
    import pandas as pd

    wanted = list(assets or ("US2000_N", "XAUUSD_op", "USSPX500_N", "USOUSD_op", "DXY"))
    report: Dict[str, Any] = {
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "payout": payout,
        "assets": {},
    }
    for asset in wanted:
        parquet_path = DEFAULT_PARQUET.parent / f"{asset}.parquet"
        if not parquet_path.is_file():
            raise ValueError(f"discovery parquet not found for {asset}: {parquet_path}")
        frame = pd.read_parquet(parquet_path)
        records = frame.to_dict("records")
        discovery = [row for row in records if row.get("split") == "discovery"]
        if not discovery:
            raise ValueError(f"parquet has no discovery rows for {asset}")
        caps = derive_caps(discovery)
        prepared = prepare_rows(discovery, caps=caps)
        curve = CalibrationCurve()
        condition_risk, metrics = derive_condition_policy(
            prepared,
            curve,
            {},
            payout=payout,
            min_support=min_support,
            include_score=False,
        )
        condition_risk["profile_id"] = f"{asset}-risk-v1"
        condition_risk["asset"] = asset
        action_counts = dict(
            Counter(
                policy.get("action", "allow")
                for policy in (condition_risk.get("conditions") or {}).values()
            )
        )
        fit_metadata = {
            "asset": asset,
            "profile_id": f"{asset}-risk-v1",
            "source_parquet": str(parquet_path),
            "source_split": "discovery",
            "provenance": "synthetic_5s",
            "payout": payout,
            "breakeven": round(1.0 / (1.0 + payout), 6),
            "condition_action_counts": action_counts,
            "condition_risk_scenarios": len(metrics),
            "derivation": "all_candidate_discovery_conditions",
            "note": (
                "Trained risk profile derived from discovery candidate outcomes; "
                "refine with out-of-sample v5 package decisions at promotion time."
            ),
        }
        path = risk_profile_path_for(asset)
        if write:
            payload = {
                "schema_version": "1.0.0",
                "profile_id": f"{asset}-risk-v1",
                "asset": asset,
                "condition_risk": condition_risk,
                "fit_metadata": fit_metadata,
            }
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(payload, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        report["assets"][asset] = {
            "risk_profile_path": str(path),
            "asset": asset,
            "profile_id": f"{asset}-risk-v1",
            "condition_action_counts": action_counts,
            "condition_metrics": metrics,
            "fit_metadata": fit_metadata,
        }
    report_dir = ANALYSIS_ROOT / "trained_risk"
    report_dir.mkdir(parents=True, exist_ok=True)
    (report_dir / "risk_profiles.json").write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    lines = [
        "# Trained risk profiles",
        "",
        f"Payout {payout} / breakeven {round(1.0 / (1.0 + payout), 6)}.",
        "Derived from discovery candidate outcomes per asset; cautious floors use probability + expected value.",
        "",
        "| Asset | Wait | Cautious | Allow | Scenarios |",
        "|---|---:|---:|---:|---:|",
    ]
    for asset, entry in report["assets"].items():
        counts = entry["condition_action_counts"]
        lines.append(
            f"| {asset} | {counts.get('wait', 0)} | {counts.get('cautious', 0)} | "
            f"{counts.get('allow', 0)} | {len(entry['condition_metrics'])} |"
        )
    (report_dir / "risk_profiles.md").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )
    return report


def render_fit_markdown(results: Mapping[str, Any]) -> str:
    lines = [
        f"# Manual profile fit — {results['asset']}",
        "",
        f"Source: `{results['parquet']}`",
        f"Payout {results['payout']} / breakeven {results['breakeven']}.",
        f"Fitted on discovery only ({results['splits']['discovery']} rows); "
        f"holdout {results['splits']['holdout']} rows; live validation "
        f"{results['splits']['live_validation']} rows.",
        "",
        "## Calibration curve",
        "",
        f"- fitted: {results['curve']['fitted']}",
        f"- slope: {results['curve']['slope']}",
        f"- intercept: {results['curve']['intercept']}",
        "",
        "## Data-derived probability bands",
        "",
        "| Band | Min probability | Cap | Admission | Basis |",
        "|---|---:|---:|---|---|",
    ]
    deriv = results.get("band_derivation") or {}
    for band in results["bands"]:
        basis = (deriv.get(str(band["id"])) or {}).get("basis", "")
        lines.append(
            f"| {band['id']} | {band['min_probability']} | {band['cap']} | "
            f"{band['admission']} | {basis} |"
        )
    lines.extend(
        [
            "",
            "## Split diagnostics",
            "",
            "| Split | N | Actual win% | Mean predicted | Brier | AUC |",
            "|---|---:|---:|---:|---:|---:|",
        ]
    )
    for split, entry in (results.get("diagnostics") or {}).items():
        actual = entry.get("actual_win_rate")
        mean_pred = entry.get("mean_predicted")
        lines.append(
            f"| {split} | {entry.get('n')} | "
            f"{'n/a' if actual is None else f'{actual*100:.2f}%'} | "
            f"{'n/a' if mean_pred is None else f'{mean_pred*100:.2f}%'} | "
            f"{entry.get('brier')} | {entry.get('auc')} |"
        )
    lines.extend(["", "## Profiles", ""])
    for name, profile in (results.get("profiles") or {}).items():
        lines.append(f"### {name}")
        lines.append("")
        lines.append(f"- allowed families: {', '.join(profile['allowed_families']) or 'all'}")
        lines.append(f"- cooldown: {profile['cooldown_seconds']}s")
        lines.append(f"- gate: {json.dumps(profile['gate'], sort_keys=True)}")
        lines.append(
            f"- promotion: {profile['promotion']['status']} "
            f"({profile['promotion']['rule']})"
        )
        lines.append("")
        lines.append(
            "| Split | Trades | Decided | Win% | EV | Wilson low | Max DD | Max streak |"
        )
        lines.append("|---|---:|---:|---:|---:|---:|---:|---:|")
        for split, stats in profile["splits"].items():
            rate = stats.get("win_rate")
            ev = stats.get("ev")
            lines.append(
                f"| {split} | {stats.get('trades')} | {stats.get('decided')} | "
                f"{'n/a' if rate is None else f'{rate*100:.2f}%'} | "
                f"{'n/a' if ev is None else f'{ev:+.4f}'} | "
                f"{stats.get('wilson_low')} | {stats.get('max_drawdown')} | "
                f"{stats.get('max_losing_streak')} |"
            )
        lines.append("")
    lines.extend(["", "## Condition risk envelope", ""])
    counts = results.get("condition_action_counts") or {}
    lines.append(
        f"Actions: allow={counts.get('allow', 0)}, cautious={counts.get('cautious', 0)}, "
        f"wait={counts.get('wait', 0)} (derived on discovery only)."
    )
    lines.append("")
    lines.append(
        "| Condition | Action | N | Win% | EV | Wilson low | Observed max DD | Max streak | Max DD limit | Streak limit |"
    )
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|")
    condition_metrics = results.get("condition_metrics") or {}
    condition_policies = (results.get("condition_risk") or {}).get("conditions") or {}
    for key in sorted(condition_metrics):
        metric = condition_metrics[key]
        policy = condition_policies.get(key) or {}
        rate = metric.get("win_rate")
        ev = metric.get("ev")
        lines.append(
            f"| {key} | {policy.get('action', 'allow')} | {metric.get('decided')} | "
            f"{'n/a' if rate is None else f'{rate*100:.2f}%'} | "
            f"{'n/a' if ev is None else f'{ev:+.4f}'} | "
            f"{metric.get('wilson_low')} | {metric.get('observed_max_drawdown_usd')} | "
            f"{metric.get('observed_max_losing_streak')} | "
            f"{policy.get('max_drawdown_usd', 'n/a')} | {policy.get('max_losing_streak', 'n/a')} |"
        )
    lines.extend(
        [
            "",
            "## Reliability (holdout)",
            "",
            "| Decile | N | Score range | Predicted | Actual | EV |",
            "|---:|---:|---|---:|---:|---:|",
        ]
    )
    for row in (results.get("reliability") or {}).get("holdout", []):
        lines.append(
            f"| {row['decile']} | {row['n']} | {row['score_min']}–{row['score_max']} | "
            f"{row['predicted']*100:.2f}% | {row['actual']*100:.2f}% | {row['ev']:+.4f} |"
        )
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Backtesting saved profiles


def load_saved_profiles(
    *,
    settings_path: Optional[Path] = None,
) -> Dict[str, EventDrivenCalibration]:
    """Load the static per-asset profiles pinned in ``signal_sets.manual``."""
    source = settings_path or (ROOT / "settings.json")
    payload = json.loads(source.read_text(encoding="utf-8"))
    manual = ((payload.get("signal_sets") or {}).get("manual") or {})
    profiles_map = manual.get("profiles")
    if not isinstance(profiles_map, Mapping) or not profiles_map:
        raise ValueError("settings.json manual signal set has no pinned profiles")
    profiles: Dict[str, EventDrivenCalibration] = {}
    for symbol, value in profiles_map.items():
        cal_path = Path(str(value))
        if not cal_path.is_absolute():
            cal_path = ROOT / cal_path
        profiles[str(symbol)] = EventDrivenCalibration.load(str(cal_path))
    return profiles


def backtest_saved_profiles(
    parquet_path: Path = DEFAULT_PARQUET,
    *,
    profile_ids: Optional[Sequence[str]] = None,
    payout: float = PAYOUT,
) -> Dict[str, Any]:
    import pandas as pd

    frame = pd.read_parquet(parquet_path)
    records = frame.to_dict("records")
    splits = {
        "discovery": [row for row in records if row.get("split") == "discovery"],
        "holdout": [row for row in records if row.get("split") == "holdout"],
        "live_validation": [row for row in records if row.get("split") == "live_validation"],
    }
    saved = load_saved_profiles()
    wanted = set(profile_ids or ())
    if wanted:
        saved = {
            symbol: calibration
            for symbol, calibration in saved.items()
            if symbol in wanted
            or str(getattr(calibration, "profile_id", "") or "") in wanted
        }
    report: Dict[str, Any] = {
        "asset": str(records[0].get("asset") or "XAUUSD_op") if records else "XAUUSD_op",
        "parquet": str(parquet_path),
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "profiles": {},
    }
    for symbol, calibration in saved.items():
        profile_id = str(
            getattr(calibration, "profile_id", None) or symbol
        )
        prepared_by_split = {
            split: prepare_rows(rows, caps=calibration.evidence_caps)
            for split, rows in splits.items()
        }
        sources = getattr(calibration, "sources", ()) or ()
        profile_report: Dict[str, Any] = {
            "asset": symbol,
            "profile_id": profile_id,
            "calibration_path": str(sources[-1]) if sources else "",
            "allowed_families": list(calibration.allowed_families),
            "cooldown_seconds": calibration.signal_cooldown_seconds,
            "bands": [dict(band) for band in calibration.probability_bands],
            "band_derivation": dict(calibration.band_derivation),
            "fit_metadata": dict(calibration.fit_metadata),
            "condition_action_counts": dict(
                Counter(
                    policy.get("action", "allow")
                    for policy in (
                        (calibration.condition_risk or {}).get("conditions") or {}
                    ).values()
                )
            ),
            "splits": {},
            "promotion": dict(calibration.fit_metadata.get("promotion") or {}),
        }
        score_floor = float(calibration.decision.min_score_for(1))
        gate = calibration.context_card_gate.to_dict()
        v2_mode = bool(getattr(calibration, "profile_calibration", None))
        if v2_mode:
            from tools.manual.v2_profiles import (
                active_hours_for_split,
                load_search_policy,
                load_v2_bundle_policy,
                prepare_v2_rows,
                simulate_v2,
            )

            bundle, matcher_policy = load_v2_bundle_policy()
            search_policy = load_search_policy(symbol)
            playbooks = sorted(
                list(bundle.playbook.get("playbooks") or []),
                key=lambda item: (
                    int(item.get("priority", 999) or 999),
                    str(item.get("id") or ""),
                ),
            )
        for split, prepared in prepared_by_split.items():
            if v2_mode:
                raw_rows = splits[split]
                prepared_rows = prepare_v2_rows(
                    raw_rows, bundle=bundle, policy=matcher_policy
                )
                stats = simulate_v2(
                    prepared_rows,
                    calibration=calibration.profile_calibration,
                    bands=calibration.probability_bands,
                    gate=gate,
                    cooldown_seconds=calibration.signal_cooldown_seconds,
                    condition_risk=calibration.condition_risk,
                    allowed_families=calibration.allowed_families,
                    payout=payout,
                    use_oof=False,
                    hours=active_hours_for_split(symbol, split, search_policy),
                    scorecard=bundle.scorecard,
                    playbooks=playbooks,
                )
            else:
                stats = simulate_profile(
                    prepared,
                    weights=calibration.weights,
                    curve=calibration.calibration,
                    bands=calibration.probability_bands,
                    gate=gate,
                    cooldown_seconds=calibration.signal_cooldown_seconds,
                    allowed_families=calibration.allowed_families,
                    score_floor=score_floor,
                    payout=payout,
                    condition_risk=calibration.condition_risk,
                )
            profile_report["splits"][split] = {
                key: value for key, value in stats.items() if key != "trades_detail"
            }
        profile_report["reliability"] = (
            {}
            if v2_mode
            else {
                "holdout": reliability_table(
                    prepared_by_split["holdout"],
                    weights=calibration.weights,
                    curve=calibration.calibration,
                )
            }
        )
        report["profiles"][profile_id] = profile_report
    report_dir = ANALYSIS_ROOT / str(report["asset"])
    report_dir.mkdir(parents=True, exist_ok=True)
    (report_dir / "offline_backtest.json").write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (report_dir / "offline_backtest.md").write_text(
        render_backtest_markdown(report), encoding="utf-8"
    )
    return report


def render_backtest_markdown(report: Mapping[str, Any]) -> str:
    lines = [
        f"# Offline manual backtest — {report['asset']}",
        "",
        f"Source: `{report['parquet']}`",
        "",
    ]
    for name, profile in (report.get("profiles") or {}).items():
        lines.append(f"## {name}")
        lines.append("")
        lines.append(f"- allowed families: {', '.join(profile['allowed_families']) or 'all'}")
        lines.append(f"- cooldown: {profile['cooldown_seconds']}s")
        lines.append(f"- promotion: {profile['promotion'].get('status', 'experimental')}")
        lines.append("")
        lines.append("| Split | Trades | Decided | Win% | EV | Wilson low | Max DD | Max streak |")
        lines.append("|---|---:|---:|---:|---:|---:|---:|---:|")
        for split, stats in profile["splits"].items():
            rate = stats.get("win_rate")
            ev = stats.get("ev")
            lines.append(
                f"| {split} | {stats.get('trades')} | {stats.get('decided')} | "
                f"{'n/a' if rate is None else f'{rate*100:.2f}%'} | "
                f"{'n/a' if ev is None else f'{ev:+.4f}'} | "
                f"{stats.get('wilson_low')} | {stats.get('max_drawdown')} | "
                f"{stats.get('max_losing_streak')} |"
            )
        lines.append("")
    return "\n".join(lines) + "\n"
