"""Candidate-profile search over discovery, validated on held-out splits.

This module searches a small, predeclared grid of fitted rubric variants,
condition policies, probability floors, context gates, cooldowns, and
condition-risk limits. Selection uses discovery outcomes only; holdout
(Dec 11 + live validation) is reported afterward and never used for fitting.
"""

from __future__ import annotations

import json
import math
import time
from collections import defaultdict, deque
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from engines.risk.condition import (
    condition_entry,
    condition_facts,
    condition_candidate_keys,
    condition_wait_status,
    new_condition_state,
    record_realized_outcome,
    record_shadow_outcome,
    resolve_condition,
    roll_condition_day,
)
from engines.signal.event_driven.calibration import EventDrivenCalibration
from engines.signal.event_driven.decision import CalibrationCurve, EvidenceCaps
from tools.manual.offline import (
    ANALYSIS_ROOT,
    DEFAULT_PARQUET,
    PAYOUT,
    _fit_curve,
    _gate_failures,
    _score_floor_for_probability,
    _wilson,
    derive_caps,
    derive_decision_settings,
    fit_weights,
    normalize_family_weights,
    prepare_rows,
    simulate_profile,
    weights_from_family_map,
)

MANUAL_CONFIG_ROOT = Path(__file__).resolve().parents[2] / "config" / "manual"
CAUTIOUS_PROBABILITY_FLOOR = 0.547634
CONDITION_MIN_SUPPORT = 150

MODEL_VARIANTS: Tuple[Dict[str, Any], ...] = (
    {
        "name": "per_family_l2_0.05_p90",
        "cap_quantile": 0.90,
        "l2": 0.05,
        "pooled": False,
    },
    {
        "name": "per_family_l2_0.20_p90",
        "cap_quantile": 0.90,
        "l2": 0.20,
        "pooled": False,
    },
    {
        "name": "per_family_l2_0.05_p80",
        "cap_quantile": 0.80,
        "l2": 0.05,
        "pooled": False,
    },
    {
        "name": "pooled_l2_0.05_p90",
        "cap_quantile": 0.90,
        "l2": 0.05,
        "pooled": True,
    },
)

PMIN_GRID = (0.46, 0.47, 0.48, 0.49, 0.50, 0.505, 0.51, 0.515, 0.52, 0.525, 0.53)
COOLDOWN_GRID = (45.0, 60.0, 75.0)
ALLOW_THRESHOLDS = (0.54, 0.53, 0.52, 0.51, 0.505, 0.50)
CAUTIOUS_THRESHOLDS = (0.50, 0.48, 0.0)
BASE_TIER_RANGES = {
    "conservative": (26.0, 42.0),
    "balanced": (32.0, 52.0),
    "aggressive": (40.0, 120.0),
}
TIER_RANGES = {
    "conservative": (22.0, 34.0),
    "balanced": (28.0, 42.0),
    "aggressive": (32.0, 90.0),
}
RISK_GRID = (
    (3.0, 2),
    (3.0, 3),
    (5.0, 3),
    (5.0, 5),
    (8.0, 4),
    (8.0, 5),
    (12.0, 4),
    (12.0, 6),
    (20.0, 6),
)
RISK_DD_GRID = tuple(item[0] for item in RISK_GRID)
RISK_STREAK_GRID = tuple(item[1] for item in RISK_GRID)


def _span_hours(rows: Sequence[Mapping[str, Any]]) -> float:
    stamps = [float(row.get("timestamp") or 0.0) for row in rows]
    return (max(stamps) - min(stamps)) / 3600.0 if stamps else 0.0


def _row_condition_keys(row: Mapping[str, Any]) -> Tuple[str, ...]:
    return tuple(condition_candidate_keys(condition_facts(row)))


def _condition_metrics(
    rows: Sequence[Mapping[str, Any]], *, payout: float = PAYOUT
) -> Dict[str, Dict[str, Any]]:
    """Per-condition sequence/outcome metrics from discovery candidates."""
    grouped: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        if row.get("outcome") not in ("win", "loss"):
            continue
        for key in _row_condition_keys(row):
            grouped[key].append(row)
    metrics: Dict[str, Dict[str, Any]] = {}
    for key, subset in grouped.items():
        if len(subset) < CONDITION_MIN_SUPPORT:
            continue
        ordered = sorted(
            subset,
            key=lambda row: (
                float(row.get("timestamp") or 0.0),
                str(row.get("_family") or ""),
            ),
        )
        wins = sum(1 for row in ordered if row.get("outcome") == "win")
        losses = len(ordered) - wins
        pnl = 0.0
        peak = 0.0
        max_dd = 0.0
        streak = 0
        max_streak = 0
        for row in ordered:
            if row.get("outcome") == "win":
                pnl += payout
                streak = 0
            else:
                pnl -= 1.0
                streak += 1
                max_streak = max(max_streak, streak)
            peak = max(peak, pnl)
            max_dd = min(max_dd, pnl - peak)
        win_rate = wins / len(ordered)
        low, high = _wilson(wins, len(ordered))
        metrics[key] = {
            "n": len(ordered),
            "wins": wins,
            "losses": losses,
            "win_rate": round(win_rate, 6),
            "ev": round(win_rate * payout - (1.0 - win_rate), 6),
            "wilson_low": None if low is None else round(low, 6),
            "wilson_high": None if high is None else round(high, 6),
            "observed_max_drawdown_usd": round(abs(max_dd), 6),
            "observed_max_losing_streak": int(max_streak),
        }
    return metrics


def _policy_candidates(
    metrics: Mapping[str, Mapping[str, Any]]
) -> List[Dict[str, Any]]:
    """Build unique allow/cautious/wait condition policy partitions."""
    seen: Dict[Tuple[Tuple[str, str], ...], Dict[str, Any]] = {}
    for allow_t in ALLOW_THRESHOLDS:
        for cautious_t in CAUTIOUS_THRESHOLDS:
            if cautious_t > allow_t:
                continue
            actions: Dict[str, str] = {}
            for key, metric in metrics.items():
                win_rate = float(metric["win_rate"])
                if win_rate >= allow_t:
                    actions[key] = "allow"
                elif win_rate >= cautious_t:
                    actions[key] = "cautious"
                else:
                    actions[key] = "wait"
            signature = tuple(sorted(actions.items()))
            if signature in seen:
                continue
            counts = defaultdict(int)
            for action in actions.values():
                counts[action] += 1
            seen[signature] = {
                "name": f"allow>={allow_t}|cautious>={cautious_t}",
                "allow_threshold": allow_t,
                "cautious_threshold": cautious_t,
                "actions": actions,
                "counts": dict(counts),
            }
    return list(seen.values())


def _action_arrays(
    rows: Sequence[Mapping[str, Any]], actions: Mapping[str, str]
) -> np.ndarray:
    codes = np.full(len(rows), 2, dtype=np.int8)  # default allow
    for index, row in enumerate(rows):
        for key in _row_condition_keys(row):
            action = actions.get(key)
            if action is None:
                continue
            codes[index] = 0 if action == "wait" else 1 if action == "cautious" else 2
            break
    return codes


def _build_variant(
    variant: Mapping[str, Any],
    discovery: Sequence[Mapping[str, Any]],
    holdout: Sequence[Mapping[str, Any]],
    live: Sequence[Mapping[str, Any]],
) -> Dict[str, Any]:
    caps = derive_caps(discovery, quantile=float(variant["cap_quantile"]))
    family_weights = fit_weights(
        discovery,
        caps=caps,
        l2=float(variant["l2"]),
        pooled=bool(variant["pooled"]),
    )
    weights_nested = weights_from_family_map(family_weights)
    flat_weights = normalize_family_weights(family_weights)
    prepared_discovery = prepare_rows(discovery, caps=caps)
    prepared_holdout = prepare_rows(holdout, caps=caps)
    prepared_live = prepare_rows(live, caps=caps)
    scored: List[Tuple[float, int]] = []
    for row in prepared_discovery:
        if row.get("outcome") not in ("win", "loss"):
            continue
        score = _score_row(row, flat_weights)
        if score is None:
            continue
        scored.append((score, 1 if row.get("outcome") == "win" else 0))
    curve = _fit_curve([item[0] for item in scored], [item[1] for item in scored])
    prepared_splits = {
        "discovery": prepared_discovery,
        "holdout": prepared_holdout,
        "live_validation": prepared_live,
    }
    for prepared_rows in prepared_splits.values():
        for row in prepared_rows:
            score = _score_row(row, flat_weights)
            if score is not None:
                row["_score"] = score
    return {
        "name": str(variant["name"]),
        "cap_quantile": float(variant["cap_quantile"]),
        "l2": float(variant["l2"]),
        "pooled": bool(variant["pooled"]),
        "caps": caps,
        "family_weights": family_weights,
        "weights_nested": weights_nested,
        "curve": curve,
        "prepared": prepared_splits,
    }


def _score_row(row: Mapping[str, Any], flat_weights: Mapping[str, Any]) -> Optional[float]:
    from tools.manual.offline import _score_with_weights

    return _score_with_weights(
        row.get("_evidence") or {},
        flat_weights.get(str(row.get("_family") or ""), {}),
    )


def _prepared_arrays(
    rows: Sequence[Mapping[str, Any]],
    flat_weights: Mapping[str, Any],
    curve: CalibrationCurve,
    known_condition_keys: Optional[set] = None,
) -> Dict[str, Any]:
    """Precompute scoring/time/outcome arrays for fast static search."""
    timestamps: List[float] = []
    probabilities: List[float] = []
    scores: List[float] = []
    outcomes: List[int] = []
    key_ids: List[int] = []
    row_keys: List[Optional[str]] = []
    key_map: Dict[Tuple[int, str], int] = {}
    kept_rows: List[Mapping[str, Any]] = []
    for row in sorted(rows, key=lambda item: (float(item.get("timestamp") or 0.0), str(item.get("_family") or ""))):
        score = _score_row(row, flat_weights)
        if score is None:
            continue
        outcome = str(row.get("outcome") or "")
        if outcome == "win":
            code = 1
        elif outcome == "loss":
            code = 0
        elif outcome == "draw":
            code = 2
        else:
            continue
        probability, _ = curve.probability(score)
        key = (int(row.get("event_id") or 0), str(row.get("trigger_level") or ""))
        key_id = key_map.setdefault(key, len(key_map))
        condition_keys = _row_condition_keys(row)
        resolved_key: Optional[str] = None
        if known_condition_keys:
            for candidate in condition_keys:
                if candidate in known_condition_keys:
                    resolved_key = candidate
                    break
        timestamps.append(float(row.get("timestamp") or 0.0))
        probabilities.append(float(probability))
        scores.append(float(score))
        outcomes.append(code)
        key_ids.append(key_id)
        row_keys.append(resolved_key)
        kept_rows.append(row)
    return {
        "rows": kept_rows,
        "timestamps": np.asarray(timestamps, dtype=float),
        "timestamps_list": timestamps,
        "probabilities": np.asarray(probabilities, dtype=float),
        "probabilities_list": probabilities,
        "scores": np.asarray(scores, dtype=float),
        "scores_list": scores,
        "outcomes": np.asarray(outcomes, dtype=np.int8),
        "outcomes_list": outcomes,
        "key_ids": np.asarray(key_ids, dtype=np.int32),
        "key_ids_list": key_ids,
        "row_keys": row_keys,
        "gate_masks": [
            np.asarray(
                [not _gate_failures(row, gate) for row in kept_rows],
                dtype=bool,
            )
            for gate in GATE_GRID
        ],
        "action_arrays": {},
    }


def _fast_static_eval(
    arrays: Mapping[str, Any],
    action_codes: np.ndarray,
    gate_mask: np.ndarray,
    *,
    pmin: float,
    cooldown: float,
    payout: float,
    span_hours: float,
) -> Dict[str, Any]:
    """Fast one-open-trade static simulation (without dynamic risk state)."""
    probabilities = arrays["probabilities"]
    eligible = (
        (probabilities >= pmin)
        & (action_codes != 0)
        & ((action_codes == 2) | (probabilities >= CAUTIOUS_PROBABILITY_FLOOR))
        & gate_mask
    )
    indices = np.flatnonzero(eligible)
    timestamps = arrays["timestamps_list"]
    outcomes = arrays["outcomes_list"]
    key_ids = arrays["key_ids_list"]
    last_entry = -1e18
    last_key: Dict[int, float] = {}
    trades = wins = losses = draws = 0
    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    streak = 0
    max_streak = 0
    for index in indices.tolist():
        timestamp = timestamps[index]
        if timestamp - last_entry < 60.0:
            continue
        key_id = key_ids[index]
        previous = last_key.get(key_id)
        if previous is not None and timestamp - previous < cooldown:
            continue
        last_entry = timestamp
        last_key[key_id] = timestamp
        trades += 1
        outcome = outcomes[index]
        if outcome == 1:
            wins += 1
            losses_side = False
            equity += payout
            streak = 0
        elif outcome == 0:
            losses += 1
            equity -= 1.0
            streak += 1
            max_streak = max(max_streak, streak)
        else:
            draws += 1
        peak = max(peak, equity)
        max_dd = min(max_dd, equity - peak)
    decided = wins + losses
    win_rate = wins / decided if decided else None
    ev = win_rate * payout - (1.0 - win_rate) if win_rate is not None else None
    low, high = _wilson(wins, decided)
    ev_lower = (
        float(low) * payout - (1.0 - float(low)) if low is not None else -9.0
    )
    rate = trades / span_hours if span_hours > 0 else 0.0
    objective = (
        ev_lower
        - 0.0005 * abs(max_dd)
        - 0.002 * max_streak
    )
    return {
        "trades": trades,
        "decided": decided,
        "wins": wins,
        "losses": losses,
        "draws": draws,
        "trades_per_hour": round(rate, 4),
        "win_rate": None if win_rate is None else round(win_rate, 6),
        "ev": None if ev is None else round(ev, 6),
        "wilson_low": None if low is None else round(float(low), 6),
        "wilson_high": None if high is None else round(float(high), 6),
        "max_drawdown": round(float(max_dd), 6),
        "max_losing_streak": int(max_streak),
        "ev_lower": round(ev_lower, 6),
        "objective": round(objective, 6),
    }


def _fast_dynamic_eval(
    arrays: Mapping[str, Any],
    gate_mask: np.ndarray,
    *,
    pmin: float,
    cooldown: float,
    payout: float,
    span_hours: float,
    score_floor: float,
    condition_risk: Mapping[str, Any],
) -> Dict[str, Any]:
    """Fast full condition-risk simulation matching offline.simulate_profile."""
    conditions = condition_risk.get("conditions") or {}
    default_policy = condition_risk.get("default") or {"action": "allow"}
    timestamps = arrays["timestamps_list"]
    probabilities = arrays["probabilities_list"]
    scores = arrays["scores_list"]
    outcomes = arrays["outcomes_list"]
    key_ids = arrays["key_ids_list"]
    row_keys = arrays["row_keys"]
    gate_list = gate_mask.tolist()
    state = new_condition_state()
    pending_shadow: deque = deque()
    pending_realized: deque = deque()
    last_entry = -1e18
    last_key: Dict[int, float] = {}
    trades = wins = losses = draws = 0
    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    streak = 0
    max_streak = 0
    last_day = None
    day_bucket = int(timestamps[0] // 86400) if timestamps else 0
    for index, timestamp in enumerate(timestamps):
        bucket = int(timestamp // 86400)
        if bucket != day_bucket:
            day_bucket = bucket
            roll_condition_day(state, timestamp)
        while pending_shadow and pending_shadow[0][0] <= timestamp:
            _, key, outcome = pending_shadow.popleft()
            entry = condition_entry(state, key)
            record_shadow_outcome(entry, outcome)
        while pending_realized and pending_realized[0][0] <= timestamp:
            _, key, outcome, profit, policy = pending_realized.popleft()
            entry = condition_entry(state, key)
            record_realized_outcome(
                entry,
                outcome,
                profit,
                timestamp=timestamp,
                policy=policy,
            )
        key = row_keys[index]
        if key is None:
            key = "default"
            policy = default_policy
        else:
            policy = conditions.get(key) or default_policy
        action = str(policy.get("action") or "allow")
        resolved = {"key": key, "action": action, "policy": policy}
        entry = condition_entry(state, key)
        waiting, _, _ = condition_wait_status(entry, resolved, condition_risk)
        outcome_code = outcomes[index]
        if waiting:
            if outcome_code in (0, 1):
                pending_shadow.append(
                    (
                        timestamp + 60.0,
                        key,
                        "win" if outcome_code == 1 else "loss",
                    )
                )
            continue
        score = scores[index]
        probability = probabilities[index]
        if action == "cautious":
            min_score = policy.get("min_score")
            if min_score is not None and score < float(min_score):
                continue
            min_prob = policy.get("min_probability")
            if min_prob is not None and probability < float(min_prob):
                continue
            min_ev = policy.get("min_expected_value")
            if min_ev is not None:
                expected_value = probability * (1.0 + payout) - 1.0
                if expected_value < float(min_ev):
                    continue
        if score < score_floor or probability < pmin:
            continue
        if not gate_list[index]:
            continue
        if timestamp - last_entry < 60.0:
            continue
        key_id = key_ids[index]
        effective_cooldown = cooldown
        if action == "cautious":
            effective_cooldown *= max(
                0.0, float(policy.get("cooldown_multiplier", 1.0) or 1.0)
            )
        previous = last_key.get(key_id)
        if previous is not None and timestamp - previous < effective_cooldown:
            continue
        last_entry = timestamp
        last_key[key_id] = timestamp
        trades += 1
        if outcome_code == 1:
            wins += 1
            equity += payout
            streak = 0
            outcome_text = "win"
            profit = payout
        elif outcome_code == 0:
            losses += 1
            equity -= 1.0
            streak += 1
            max_streak = max(max_streak, streak)
            outcome_text = "loss"
            profit = -1.0
        else:
            draws += 1
            outcome_text = "draw"
            profit = 0.0
        peak = max(peak, equity)
        max_dd = min(max_dd, equity - peak)
        pending_realized.append(
            (timestamp + 60.0, key, outcome_text, profit, policy)
        )
    decided = wins + losses
    win_rate = wins / decided if decided else None
    ev = win_rate * payout - (1.0 - win_rate) if win_rate is not None else None
    low, high = _wilson(wins, decided)
    ev_lower = (
        float(low) * payout - (1.0 - float(low)) if low is not None else -9.0
    )
    objective = ev_lower - 0.0005 * abs(max_dd) - 0.002 * max_streak
    return {
        "trades": trades,
        "decided": decided,
        "wins": wins,
        "losses": losses,
        "draws": draws,
        "trades_per_hour": round(trades / span_hours, 4) if span_hours else 0.0,
        "win_rate": None if win_rate is None else round(win_rate, 6),
        "ev": None if ev is None else round(ev, 6),
        "wilson_low": None if low is None else round(float(low), 6),
        "wilson_high": None if high is None else round(float(high), 6),
        "max_drawdown": round(float(max_dd), 6),
        "max_losing_streak": int(max_streak),
        "ev_lower": round(ev_lower, 6),
        "objective": round(objective, 6),
    }


def _condition_risk_payload(
    metrics: Mapping[str, Mapping[str, Any]],
    actions: Mapping[str, str],
    curve: CalibrationCurve,
    *,
    pmin: float,
    payout: float,
    dd_budget: float,
    streak_budget: int,
    allow_threshold: Optional[float] = None,
    cautious_threshold: Optional[float] = None,
) -> Dict[str, Any]:
    cautious_probability = min(
        0.99, max(CAUTIOUS_PROBABILITY_FLOOR, float(pmin) + 0.005)
    )
    cautious_score = _score_floor_for_probability(curve, cautious_probability)
    conditions: Dict[str, Any] = {}
    for key, metric in sorted(metrics.items()):
        action = str(actions.get(key) or "wait")
        policy: Dict[str, Any] = {
            "action": action,
            "allow_martingale": action == "allow",
            "cooldown_multiplier": 2.0 if action == "cautious" else 1.0,
            "derivation": dict(metric),
        }
        if action in ("allow", "cautious"):
            policy["max_drawdown_usd"] = round(
                max(
                    2.0,
                    min(
                        float(dd_budget),
                        float(math.ceil(float(metric["observed_max_drawdown_usd"]))),
                    ),
                ),
                6,
            )
            policy["max_losing_streak"] = int(
                max(
                    2,
                    min(
                        int(streak_budget),
                        int(metric["observed_max_losing_streak"]),
                    ),
                )
            )
            if action == "cautious":
                policy["min_probability"] = round(cautious_probability, 6)
                policy["min_score"] = round(cautious_score, 6)
        conditions[key] = policy
    breakeven = 1.0 / (1.0 + payout)
    return {
        "schema_version": "1.0.0",
        "taxonomy": {
            "levels": [
                ["volatility.state"],
                ["volatility.state", "auction_state.label"],
                ["volatility.state", "auction_state.label", "walk_relation"],
            ],
            "fallback": "deepest_supported_parent",
        },
        "default": {
            "action": "allow",
            "max_drawdown_usd": round(float(dd_budget), 6),
            "max_losing_streak": int(streak_budget),
            "allow_martingale": False,
        },
        "conditions": conditions,
        "state_rules": {
            "breach_action": "wait",
            "reset": ["condition_change", "utc_day_rollover"],
            "shadow_recovery": {
                "prior_alpha": 1.0,
                "prior_beta": 1.0,
                "confidence": 0.8,
                "min_shadow_trades": 8,
                "breakeven": round(breakeven, 6),
            },
        },
        "risk_budget": {
            "max_drawdown_usd": float(dd_budget),
            "max_losing_streak": int(streak_budget),
            "shadow_confidence": 0.8,
            "min_shadow_trades": 8,
        },
        "derivation": {
            "source_split": "discovery",
            "source_provenance": "synthetic_5s",
            "payout": payout,
            "breakeven": round(breakeven, 6),
            "allow_threshold": allow_threshold,
            "cautious_threshold": cautious_threshold,
            "condition_metrics": dict(metrics),
        },
    }


# Imported after helper functions to keep the public offline module importable
from tools.manual.offline import GATE_GRID  # noqa: E402


def _bands_for_profile(
    prepared_discovery: Sequence[Mapping[str, Any]],
    curve: CalibrationCurve,
    *,
    pmin: float,
    payout: float,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    # Profile admission floor is the data-selected probability floor.
    bands = [
        {
            "id": "below_breakeven",
            "min_probability": 0.0,
            "cap": 1.0,
            "admission": "deny",
        },
        {
            "id": "edge_low",
            "min_probability": round(float(pmin), 6),
            "cap": 1.0,
            "admission": "allow_fixed",
        },
        {
            "id": "edge_moderate",
            "min_probability": 1.0,
            "cap": 1.0,
            "admission": "allow",
        },
        {
            "id": "edge_high",
            "min_probability": 1.0,
            "cap": 1.0,
            "admission": "allow",
        },
    ]
    # Derive higher-band thresholds only from rows admitted by this profile,
    # using discovery Wilson lower bounds at break-even.
    breakeven = 1.0 / (1.0 + payout)
    scored: List[Tuple[float, int]] = []
    for row in prepared_discovery:
        if row.get("outcome") not in ("win", "loss"):
            continue
        score = row.get("_score")
        if score is None:
            continue
        probability, _ = curve.probability(float(score))
        if probability < pmin:
            continue
        scored.append((probability, 1 if row.get("outcome") == "win" else 0))
    scored.sort(key=lambda item: item[0], reverse=True)

    def _find(margin: float, support: int) -> Optional[Dict[str, Any]]:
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
            if low is not None and low >= breakeven + margin:
                return {
                    "threshold": round(float(threshold), 6),
                    "n": len(selected),
                    "wins": wins,
                    "win_rate": round(wins / len(selected), 6),
                    "wilson_low": round(float(low), 6),
                    "wilson_high": round(float(high), 6),
                }
        return None

    moderate = _find(0.0, 80)
    high = _find(0.02, 40)
    if moderate is not None:
        bands[2]["min_probability"] = float(moderate["threshold"])
        bands[2]["cap"] = 1.5
    if high is not None:
        bands[3]["min_probability"] = float(high["threshold"])
        bands[3]["cap"] = 2.0
    derivation = {
        "payout": payout,
        "breakeven": round(breakeven, 6),
        "source_split": "discovery",
        "source_provenance": "synthetic_5s",
        "profile_admission_floor": round(float(pmin), 6),
        "profile_purpose": "discovery trade-rate target selection; experimental",
        "edge_low": {
            "basis": "profile_admission_probability_floor_for_target_trade_rate",
            "threshold": round(float(pmin), 6),
        },
        "edge_moderate": (
            {"basis": "profile_admitted_discovery_wilson_lower_ge_breakeven", **moderate}
            if moderate is not None
            else {
                "basis": "no_profile_admitted_discovery_bin_cleared",
                "threshold": 1.0,
                "cap": 1.0,
            }
        ),
        "edge_high": (
            {"basis": "profile_admitted_discovery_wilson_lower_ge_breakeven_plus_0.02", **high}
            if high is not None
            else {
                "basis": "no_profile_admitted_discovery_bin_cleared",
                "threshold": 1.0,
                "cap": 1.0,
            }
        ),
    }
    return bands, derivation


def _base_candidate_record(
    *,
    variant: Mapping[str, Any],
    policy: Mapping[str, Any],
    pmin: float,
    gate_index: int,
    cooldown: float,
    metrics: Mapping[str, Any],
    parameters: Mapping[str, Any],
) -> Dict[str, Any]:
    return {
        "variant": variant["name"],
        "policy": policy["name"],
        "allow_threshold": policy["allow_threshold"],
        "cautious_threshold": policy["cautious_threshold"],
        "policy_actions": dict(policy["actions"]),
        "pmin": float(pmin),
        "gate_index": int(gate_index),
        "gate": dict(GATE_GRID[gate_index]),
        "cooldown": float(cooldown),
        "discovery": dict(metrics),
        "parameters": dict(parameters),
    }


def _full_simulation(
    variant: Mapping[str, Any],
    split: str,
    *,
    pmin: float,
    gate: Mapping[str, Any],
    cooldown: float,
    condition_risk: Mapping[str, Any],
    bands: Sequence[Mapping[str, Any]],
    payout: float,
) -> Dict[str, Any]:
    prepared = variant["prepared"][split]
    score_floor = float(
        _score_floor_for_probability(variant["curve"], pmin)
    )
    stats = simulate_profile(
        prepared,
        weights=variant["family_weights"],
        curve=variant["curve"],
        bands=bands,
        gate=gate,
        cooldown_seconds=cooldown,
        allowed_families=(),
        score_floor=score_floor,
        payout=payout,
        condition_risk=condition_risk,
    )
    return {key: value for key, value in stats.items() if key != "trades_detail"}


def search_profiles(
    parquet_path: Path = DEFAULT_PARQUET,
    *,
    payout: float = PAYOUT,
    top_base_per_tier: int = 5,
    report_write: bool = True,
    write_profiles: bool = False,
) -> Dict[str, Any]:
    """Search three tiered profiles; selection uses discovery only."""
    import pandas as pd

    frame = pd.read_parquet(parquet_path)
    records = frame.to_dict("records")
    discovery = sorted(
        [row for row in records if row.get("split") == "discovery"],
        key=lambda row: (float(row.get("timestamp") or 0.0), str(row.get("event_id") or "")),
    )
    holdout = sorted(
        [row for row in records if row.get("split") == "holdout"],
        key=lambda row: (float(row.get("timestamp") or 0.0), str(row.get("event_id") or "")),
    )
    live = sorted(
        [row for row in records if row.get("split") == "live_validation"],
        key=lambda row: (float(row.get("timestamp") or 0.0), str(row.get("event_id") or "")),
    )
    if not discovery:
        raise ValueError("parquet has no discovery rows")
    span_hours = {
        "discovery": _span_hours(discovery),
        "holdout": _span_hours(holdout),
        "live_validation": _span_hours(live),
    }
    condition_metrics = _condition_metrics(discovery, payout=payout)
    policies = _policy_candidates(condition_metrics)
    # Precompute condition action arrays once per split/raw rows. Model variants
    # share row order, so these align after score filtering if computed per
    # variant length; build them inside variant arrays for exact alignment.
    variants: List[Dict[str, Any]] = []
    for spec in MODEL_VARIANTS:
        started = time.time()
        variant = _build_variant(spec, discovery, holdout, live)
        arrays_by_split = {
            split: _prepared_arrays(
                variant["prepared"][split],
                normalize_family_weights(variant["family_weights"]),
                variant["curve"],
                known_condition_keys=set(condition_metrics),
            )
            for split in ("discovery", "holdout", "live_validation")
        }
        # action arrays must align with kept rows from _prepared_arrays
        for split, arrays in arrays_by_split.items():
            arrays["action_arrays"] = {
                policy["name"]: _action_arrays(arrays["rows"], policy["actions"])
                for policy in policies
            }
        variant["arrays"] = arrays_by_split
        variants.append(variant)
        print(
            f"variant {variant['name']} ready in {time.time() - started:.1f}s",
            flush=True,
        )

    base_candidates: Dict[str, List[Dict[str, Any]]] = {
        tier: [] for tier in BASE_TIER_RANGES
    }
    for variant in variants:
        arrays = variant["arrays"]["discovery"]
        for policy in policies:
            action_codes = arrays["action_arrays"][policy["name"]]
            for pmin in PMIN_GRID:
                for gate_index in range(len(GATE_GRID)):
                    gate_mask = arrays["gate_masks"][gate_index]
                    for cooldown in COOLDOWN_GRID:
                        metrics = _fast_static_eval(
                            arrays,
                            action_codes,
                            gate_mask,
                            pmin=pmin,
                            cooldown=cooldown,
                            payout=payout,
                            span_hours=span_hours["discovery"],
                        )
                        if metrics["decided"] < 30:
                            continue
                        rate = metrics["trades_per_hour"]
                        for tier, (lo, hi) in BASE_TIER_RANGES.items():
                            if not (lo <= rate <= hi):
                                continue
                            candidate = _base_candidate_record(
                                variant=variant,
                                policy=policy,
                                pmin=pmin,
                                gate_index=gate_index,
                                cooldown=cooldown,
                                metrics=metrics,
                                parameters={
                                    "objective": metrics["objective"],
                                    "trades_per_hour": rate,
                                    "win_rate": metrics["win_rate"],
                                },
                            )
                            bucket = base_candidates[tier]
                            bucket.append(candidate)
        for tier in BASE_TIER_RANGES:
            base_candidates[tier].sort(
                key=lambda item: (
                    -float(item["discovery"]["objective"]),
                    -float(item["discovery"]["ev_lower"]),
                    abs(float(item["discovery"]["max_drawdown"])),
                    float(item["discovery"]["max_losing_streak"]),
                    -float(item["discovery"]["trades_per_hour"]),
                )
            )
            # keep a diverse shortlist by variant/policy/pmin/gate/cooldown
            deduped: List[Dict[str, Any]] = []
            seen = set()
            metric_seen = set()
            for item in base_candidates[tier]:
                signature = (
                    item["variant"],
                    item["policy"],
                    item["pmin"],
                    item["gate_index"],
                    item["cooldown"],
                )
                metrics_key = (
                    item["discovery"]["trades"],
                    item["discovery"]["decided"],
                    item["discovery"]["win_rate"],
                    item["discovery"]["ev"],
                    item["discovery"]["max_drawdown"],
                    item["discovery"]["max_losing_streak"],
                    item["discovery"]["trades_per_hour"],
                )
                if signature in seen or metrics_key in metric_seen:
                    continue
                seen.add(signature)
                metric_seen.add(metrics_key)
                deduped.append(item)
                if len(deduped) >= top_base_per_tier:
                    break
            base_candidates[tier] = deduped

        print("base shortlists ready", flush=True)
        for tier in BASE_TIER_RANGES:
            sample = [
                (
                    item["variant"],
                    item["policy"],
                    item["pmin"],
                    item["gate_index"],
                    item["cooldown"],
                    round(item["discovery"]["trades_per_hour"], 2),
                    item["discovery"]["win_rate"],
                    item["discovery"]["objective"],
                )
                for item in base_candidates[tier][:3]
            ]
            print(f"  base {tier}: {sample}", flush=True)

    selected: Dict[str, Any] = {}
    for tier, candidates in base_candidates.items():
        best: Optional[Tuple[Tuple[float, float, float, float, int], Dict[str, Any]]] = None
        for candidate in candidates:
            variant = next(v for v in variants if v["name"] == candidate["variant"])
            policy = next(p for p in policies if p["name"] == candidate["policy"])
            bands, band_derivation = _bands_for_profile(
                variant["prepared"]["discovery"],
                variant["curve"],
                pmin=float(candidate["pmin"]),
                payout=payout,
            )
            gate = candidate["gate"]
            cooldown = float(candidate["cooldown"])
            arrays_disc = variant["arrays"]["discovery"]
            gate_mask = arrays_disc["gate_masks"][candidate["gate_index"]]
            score_floor = _score_floor_for_probability(
                variant["curve"], float(candidate["pmin"])
            )
            for dd_budget, streak_budget in RISK_GRID:
                condition_risk = _condition_risk_payload(
                    condition_metrics,
                    policy["actions"],
                    variant["curve"],
                    pmin=float(candidate["pmin"]),
                    payout=payout,
                    dd_budget=dd_budget,
                    streak_budget=streak_budget,
                    allow_threshold=float(candidate["allow_threshold"]),
                    cautious_threshold=float(candidate["cautious_threshold"]),
                )
                full = _fast_dynamic_eval(
                    arrays_disc,
                    gate_mask,
                    pmin=float(candidate["pmin"]),
                    cooldown=cooldown,
                    payout=payout,
                    span_hours=span_hours["discovery"],
                    score_floor=score_floor,
                    condition_risk=condition_risk,
                )
                if full["decided"] < 30:
                    continue
                rate = full["trades_per_hour"]
                lo, hi = TIER_RANGES[tier]
                if not (lo <= rate <= hi):
                    continue
                objective = float(full["objective"])
                key = (
                    -objective,
                    -float(full.get("ev") or -9.0),
                    abs(float(full.get("max_drawdown") or 0.0)),
                    float(full.get("max_losing_streak") or 0.0),
                    -int(full.get("trades") or 0),
                )
                record = {
                    **candidate,
                    "variant_obj": variant,
                    "policy_obj": policy,
                    "bands": bands,
                    "band_derivation": band_derivation,
                    "condition_risk": condition_risk,
                    "condition_risk_budget": {
                        "max_drawdown_usd": dd_budget,
                        "max_losing_streak": streak_budget,
                    },
                    "full_discovery": full,
                    "objective": round(objective, 6),
                }
                if best is None or key < best[0]:
                    best = (key, record)
        if best is None:
            raise ValueError(f"no candidate profile found for tier {tier}")
        selected[tier] = best[1]
        print(
            f"selected {tier}: variant={best[1]['variant']} policy={best[1]['policy']} "
            f"pmin={best[1]['pmin']} gate={best[1]['gate_index']} cooldown={best[1]['cooldown']} "
            f"risk={best[1]['condition_risk_budget']} discovery={best[1]['full_discovery']}",
            flush=True,
        )

    # Evaluate selected profiles on holdout and live validation (no tuning).
    report: Dict[str, Any] = {
        "asset": str(discovery[0].get("asset") or "XAUUSD_op"),
        "parquet": str(parquet_path),
        "payout": payout,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "splits": {
            "discovery": len(discovery),
            "holdout": len(holdout),
            "live_validation": len(live),
            "span_hours": span_hours,
        },
        "model_variants": [v["name"] for v in variants],
        "condition_policy_candidates": len(policies),
        "tiers": TIER_RANGES,
        "risk_dd_grid": list(RISK_DD_GRID),
        "risk_streak_grid": list(RISK_STREAK_GRID),
        "profiles": {},
    }
    profile_payloads: Dict[str, Dict[str, Any]] = {}
    for tier, chosen in selected.items():
        variant = chosen["variant_obj"]
        policy = chosen["policy_obj"]
        bands = chosen["bands"]
        condition_risk = chosen["condition_risk"]
        gate = chosen["gate"]
        cooldown = float(chosen["cooldown"])
        split_results: Dict[str, Any] = {}
        for split in ("discovery", "holdout", "live_validation"):
            if split == "discovery":
                stats = chosen["full_discovery"]
            else:
                stats = _full_simulation(
                    variant,
                    split,
                    pmin=float(chosen["pmin"]),
                    gate=gate,
                    cooldown=cooldown,
                    condition_risk=condition_risk,
                    bands=bands,
                    payout=payout,
                )
            stats = dict(stats)
            stats["trades_per_hour"] = round(
                float(stats.get("trades") or 0) / span_hours[split]
                if span_hours[split]
                else 0.0,
                4,
            )
            split_results[split] = stats
        hold = split_results["holdout"]
        live_stats = split_results["live_validation"]
        profile_record = {
            "profile_id": tier,
            "variant": variant["name"],
            "policy": policy["name"],
            "allow_threshold": chosen["allow_threshold"],
            "cautious_threshold": chosen["cautious_threshold"],
            "pmin": chosen["pmin"],
            "gate_index": chosen["gate_index"],
            "gate": gate,
            "cooldown_seconds": cooldown,
            "risk_budget": chosen["condition_risk_budget"],
            "condition_action_counts": dict(
                defaultdict(int, {
                    action: sum(
                        1
                        for value in (
                            policy["actions"].values()
                        )
                        if value == action
                    )
                    for action in ("allow", "cautious", "wait")
                })
            ),
            "discovery_selection": chosen["full_discovery"],
            "splits": split_results,
            "promotion": {
                "status": "review_required",
                "note": (
                    "Selection used discovery only; user manually promotes based on "
                    "holdout/live validation evidence."
                ),
            },
        }
        report["profiles"][tier] = profile_record
        prepared_disc = variant["prepared"]["discovery"]
        decision_derived = derive_decision_settings(
            variant["curve"], bands
        )
        profile_payload = {
            "profile_id": tier,
            "mode": "manual",
            "payout_floor": round(float(payout), 6),
            "expiry_seconds": 60,
            "signal_valid_for_seconds": 8,
            "min_delta_pips": 0.0,
            "detector": {"arrival_band_atr": 0.08, "retrigger_band_atr": 0.25},
            "decision": {
                "leader_z": 2.0,
                "min_edge_hold": 0.55,
                "min_edge_visits": 5,
                **decision_derived,
            },
            "evidence_caps": asdict(variant["caps"]),
            "weights": variant["weights_nested"],
            "calibration": {
                "fitted": variant["curve"].fitted,
                "slope": variant["curve"].slope,
                "intercept": variant["curve"].intercept,
            },
            "signal_cooldown_seconds": cooldown,
            "reentry_chain": "none",
            "context_card": {"gate": gate},
            "allowed_families": [],
            "probability_bands": bands,
            "band_derivation": chosen["band_derivation"],
            "condition_risk": condition_risk,
            "fit_metadata": {
                "asset": report["asset"],
                "profile_id": tier,
                "source_parquet": str(parquet_path),
                "source_split": "discovery",
                "provenance": "synthetic_5s",
                "discovery_rows": len(discovery),
                "holdout_rows": len(holdout),
                "live_validation_rows": len(live),
                "payout": payout,
                "breakeven": round(1.0 / (1.0 + payout), 6),
                "model_variant": variant["name"],
                "condition_policy": policy["name"],
                "probability_floor": float(chosen["pmin"]),
                "target_trade_rate_per_hour": list(TIER_RANGES[tier]),
                "condition_risk_budget": chosen["condition_risk_budget"],
                "promotion": profile_record["promotion"],
            },
        }
        profile_payloads[tier] = profile_payload

    report["profile_payloads"] = profile_payloads
    if report_write or write_profiles:
        report_dir = ANALYSIS_ROOT / str(report["asset"])
        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / "profile_search.json").write_text(
            json.dumps(
                {k: v for k, v in report.items() if k != "profile_payloads"},
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
        lines = [
            f"# Manual profile search — {report['asset']}",
            "",
            f"Source: `{report['parquet']}`; payout {payout}.",
            f"Selection on discovery only ({len(discovery)} rows, {span_hours['discovery']:.2f}h); "
            f"holdout {len(holdout)} rows ({span_hours['holdout']:.2f}h); live validation "
            f"{len(live)} rows ({span_hours['live_validation']:.2f}h).",
            "",
            "| Profile | Trades/h Disc | Holdout | Live | Holdout Win% | Holdout EV | Holdout DD | Holdout Streak | Live Win% | Live EV |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for tier in ("conservative", "balanced", "aggressive"):
            stats = report["profiles"][tier]["splits"]
            d = stats["discovery"]
            h = stats["holdout"]
            l = stats["live_validation"]
            h_win = "n/a" if h.get("win_rate") is None else f"{h['win_rate']*100:.1f}%"
            h_ev = "n/a" if h.get("ev") is None else f"{h['ev']:+.4f}"
            l_win = "n/a" if l.get("win_rate") is None else f"{l['win_rate']*100:.1f}%"
            l_ev = "n/a" if l.get("ev") is None else f"{l['ev']:+.4f}"
            lines.append(
                f"| {tier} | {d.get('trades_per_hour', 0):.1f} ({d.get('trades', 0)}) | "
                f"{h.get('trades_per_hour', 0):.1f} ({h.get('trades', 0)}) | "
                f"{l.get('trades_per_hour', 0):.1f} ({l.get('trades', 0)}) | "
                f"{h_win} | {h_ev} | "
                f"{h.get('max_drawdown')} | {h.get('max_losing_streak')} | "
                f"{l_win} | {l_ev} |"
            )
        lines.extend(
            [
                "",
                "Promotion is user-reviewed from holdout/live evidence; no profile is auto-promoted.",
                "Higher probability bands (moderate/high) exist only where profile-admitted discovery bins cleared break-even lower bounds.",
            ]
        )
        (report_dir / "profile_search.md").write_text(
            "\n".join(lines) + "\n", encoding="utf-8"
        )
    if write_profiles:
        for tier, payload in profile_payloads.items():
            out_path = MANUAL_CONFIG_ROOT / str(report["asset"]) / f"{tier}.json"
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(
                json.dumps(payload, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        report["written_profiles"] = {
            tier: str(MANUAL_CONFIG_ROOT / str(report["asset"]) / f"{tier}.json")
            for tier in profile_payloads
        }
    return report


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--parquet", default=str(DEFAULT_PARQUET))
    parser.add_argument("--payout", type=float, default=PAYOUT)
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    result = search_profiles(
        Path(args.parquet), payout=args.payout, write_profiles=args.write
    )
    print(json.dumps(result["profiles"], indent=2, sort_keys=True, default=str))
