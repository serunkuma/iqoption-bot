"""Build and evaluate the frozen v2 playbook / scorecard / 8-band bundle.

v2 is a hard cut: one deterministic integer-point scorecard, one shared
probability lookup table fit from day-blocked out-of-fold discovery rows, one
integer score offset per playbook family, and the canonical eight-band schema.

Usage::

    python -m tools.playbook.v2_builder
    python -m tools.playbook.v2_builder --force
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import shutil
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from engines.signal.event_driven.playbook import (
    evaluate_vetoes,
    match_playbook,
    match_predicate,
)
from engines.signal.event_driven.scorecard_v2 import (
    BANDS_V2_SCHEMA_VERSION,
    CANONICAL_BAND_IDS,
    CANONICAL_BAND_SPECS,
    SCORECARD_V2_SCHEMA_VERSION,
    band_score_cutoffs,
    calibration_probability_v2,
    effective_score_v2,
    score_axes_v2,
    score_candidate_v2,
    validate_v2_band_table,
)
from tools.playbook.templates import (
    ASSETS,
    GLOBAL_VETOES,
    date_ranges,
    playbook_templates,
)

ROOT = Path(__file__).resolve().parents[2]
PARQUET = ROOT / "data" / "playbooks" / "v1" / "discovery" / "XAUUSD_op.parquet"
BUNDLE_ROOT = ROOT / "config" / "playbooks" / "v2"
POLICY_PATH = ROOT / "config" / "playbooks" / "matcher-policy.json"
REPORT_ROOT = ROOT / "data" / "analysis" / "manual" / "XAUUSD_op"

PLAYBOOK_ID = "iq-event-playbook-v2"
SCORECARD_ID = "iq-manual-scorecard"
SCORECARD_VERSION = "v2"
BANDS_ID = "iq-probability-bands"
BANDS_VERSION = "v2"
SCORECARD_SCHEMA_VERSION = SCORECARD_V2_SCHEMA_VERSION
POLICY_SCHEMA_VERSION = "2.0.0"
POLICY_VERSION = "2"
PAYOUT = 0.86
BREAKEVEN = 1.0 / (1.0 + PAYOUT)
TABLE_PRIOR_STRENGTH = 20.0
BAND_QUANTILES = (0.20, 0.35, 0.50, 0.65, 0.78, 0.88, 0.95)

#: Canonical break-even-anchored global action floors. The gold v2 calibration
#: table max is below break-even; the derivation metadata records the raw
#: table quantiles and why these safe floors are used as the fallback ladder.
GLOBAL_ACTION_FLOORS = (0.537634, 0.555, 0.570, 0.585, 0.600, 0.620, 0.650)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _round(value: float, digits: int = 6) -> float:
    return round(float(value), digits)


def _axis(
    axis_id: str,
    name: str,
    max_score: int,
    question: str,
    components: Sequence[Mapping[str, Any]],
) -> Dict[str, Any]:
    return {
        "id": axis_id,
        "name": name,
        "max_score": int(max_score),
        "question": question,
        "components": [dict(component) for component in components],
    }


def scorecard_axes() -> List[Dict[str, Any]]:
    """Explicit deterministic point rules for the shared v2 scorecard.

    Every component is binary (points or 0) and reads a causal context-card
    field. Missing fields simply do not match; nothing is imputed.
    """
    return [
        _axis(
            "location",
            "Location",
            3,
            "Is the candidate at a meaningful reference with distance from value?",
            [
                {
                    "id": "outside_value",
                    "points": 1,
                    "when": {
                        "field": "location.outside_value_atr",
                        "op": "abs_gte",
                        "value": 0.10,
                    },
                },
                {
                    "id": "range_extreme",
                    "points": 1,
                    "when": {
                        "any": [
                            {
                                "field": "location.range_pos_8",
                                "op": "lte",
                                "value": 0.25,
                            },
                            {
                                "field": "location.range_pos_8",
                                "op": "gte",
                                "value": 0.75,
                            },
                        ]
                    },
                },
                {
                    "id": "distance_from_poc",
                    "points": 1,
                    "when": {
                        "field": "location.distances_atr.dist_poc_3_atr",
                        "op": "abs_gte",
                        "value": 0.50,
                    },
                },
            ],
        ),
        _axis(
            "context",
            "Context",
            3,
            "Does the auction state support this reading?",
            [
                {
                    "id": "auction_primary_support",
                    "points": 1,
                    "when": {
                        "any": [
                            {
                                "all": [
                                    {
                                        "field": "reading",
                                        "op": "eq",
                                        "value": "continuation",
                                    },
                                    {
                                        "field": "auction_state.label",
                                        "op": "in",
                                        "value": ["trend", "acceptance"],
                                    },
                                ]
                            },
                            {
                                "all": [
                                    {
                                        "field": "reading",
                                        "op": "eq",
                                        "value": "rotation",
                                    },
                                    {
                                        "field": "auction_state.label",
                                        "op": "in",
                                        "value": ["balance", "rejection"],
                                    },
                                ]
                            },
                        ]
                    },
                },
                {
                    "id": "auction_probe_support",
                    "points": 1,
                    "when": {
                        "field": "auction_state.label",
                        "op": "eq",
                        "value": "probe",
                    },
                },
                {
                    "id": "value_area_overlap",
                    "points": 1,
                    "when": {
                        "any": [
                            {
                                "field": "auction_state.evidence.va_overlap_3v7",
                                "op": "gte",
                                "value": 0.55,
                            },
                            {
                                "field": "structure.va_overlap_3v7",
                                "op": "gte",
                                "value": 0.55,
                            },
                        ]
                    },
                },
            ],
        ),
        _axis(
            "trigger",
            "Trigger",
            3,
            "Is there explicit acceptance, outside-time, or favorable impulse evidence?",
            [
                {
                    "id": "acceptance_time",
                    "points": 1,
                    "when": {
                        "field": "auction_state.evidence.acceptance_time_ratio",
                        "op": "gte",
                        "value": 0.50,
                    },
                },
                {
                    "id": "time_outside_value",
                    "points": 1,
                    "when": {
                        "field": "auction_state.evidence.time_outside_value_8",
                        "op": "gte",
                        "value": 0.50,
                    },
                },
                {
                    "id": "favorable_impulse",
                    "points": 1,
                    "when": {
                        "any": [
                            {
                                "all": [
                                    {
                                        "field": "direction",
                                        "op": "eq",
                                        "value": "CALL",
                                    },
                                    {
                                        "field": "tick_walk_180s.final_30s_impulse_atr3",
                                        "op": "gte",
                                        "value": 0.25,
                                    },
                                ]
                            },
                            {
                                "all": [
                                    {
                                        "field": "direction",
                                        "op": "eq",
                                        "value": "PUT",
                                    },
                                    {
                                        "field": "tick_walk_180s.final_30s_impulse_atr3",
                                        "op": "lte",
                                        "value": -0.25,
                                    },
                                ]
                            },
                        ]
                    },
                },
            ],
        ),
        _axis(
            "structure",
            "Structure",
            2,
            "Is the short-term structure aligned or has a breakout failed?",
            [
                {
                    "id": "clear_short_term",
                    "points": 1,
                    "when": {
                        "field": "structure.short_term",
                        "op": "in",
                        "value": ["HH/HL", "LH/LL"],
                    },
                },
                {
                    "id": "breakout_or_failed_breakout",
                    "points": 1,
                    "when": {
                        "any": [
                            {
                                "field": "structure.breakout_state",
                                "op": "in",
                                "value": [
                                    "breaking_up",
                                    "breaking_down",
                                    "failed_up",
                                    "failed_down",
                                ],
                            },
                            {
                                "field": "structure.failed_breakout",
                                "op": "is_true",
                            },
                        ]
                    },
                },
            ],
        ),
        _axis(
            "volatility_session",
            "Volatility / session",
            2,
            "Is volatility suitable and the session phase tradable?",
            [
                {
                    "id": "tradable_volatility",
                    "points": 1,
                    "when": {
                        "field": "volatility.state",
                        "op": "in",
                        "value": ["active", "expanding", "stable"],
                    },
                },
                {
                    "id": "tradable_session",
                    "points": 1,
                    "when": {
                        "field": "session.phase",
                        "op": "in",
                        "value": ["first_hour", "midday", "open", "close"],
                    },
                },
            ],
        ),
        _axis(
            "path_180s",
            "Path / 180s walk",
            2,
            "Does the 180s pre-trigger walk support the candidate side?",
            [
                {
                    "id": "walk_side_relation",
                    "points": 1,
                    "when": {
                        "any": [
                            {
                                "all": [
                                    {
                                        "field": "reading",
                                        "op": "eq",
                                        "value": "continuation",
                                    },
                                    {
                                        "field": "tick_walk_180s.aligned_with_side",
                                        "op": "is_true",
                                    },
                                ]
                            },
                            {
                                "all": [
                                    {
                                        "field": "reading",
                                        "op": "eq",
                                        "value": "rotation",
                                    },
                                    {
                                        "field": "tick_walk_180s.against_side",
                                        "op": "is_true",
                                    },
                                ]
                            },
                        ]
                    },
                },
                {
                    "id": "walk_persistence",
                    "points": 1,
                    "when": {
                        "field": "tick_walk_180s.trend_persistence",
                        "op": "gte",
                        "value": 0.50,
                    },
                },
            ],
        ),
    ]


def _pava_from_counts(
    counts: Mapping[int, Sequence[int]],
    *,
    total_max: int,
    prior_mean: float,
    prior_strength: float = TABLE_PRIOR_STRENGTH,
) -> Tuple[Dict[str, float], List[Dict[str, Any]]]:
    """Isotonic (PAVA) fit of Beta-Binomial smoothed win probabilities."""
    blocks: List[Dict[str, float]] = []
    for score in range(total_max + 1):
        pair = counts.get(score, (0, 0))
        wins = float(pair[0])
        losses = float(pair[1])
        n = wins + losses
        block = {
            "start": float(score),
            "end": float(score),
            "wins": wins + float(prior_mean) * float(prior_strength),
            "weight": n + float(prior_strength),
            "count": n,
            "raw_wins": wins,
        }
        blocks.append(block)
        while len(blocks) >= 2:
            left = blocks[-2]
            right = blocks[-1]
            if left["wins"] / left["weight"] <= right["wins"] / right["weight"]:
                break
            merged = {
                "start": left["start"],
                "end": right["end"],
                "wins": left["wins"] + right["wins"],
                "weight": left["weight"] + right["weight"],
                "count": left["count"] + right["count"],
                "raw_wins": left["raw_wins"] + right["raw_wins"],
            }
            blocks[-2:] = [merged]
    values: Dict[str, float] = {}
    for block in blocks:
        value = block["wins"] / block["weight"]
        for score in range(int(block["start"]), int(block["end"]) + 1):
            values[str(score)] = _round(value)
    blocks_out = [
        {
            "start": int(block["start"]),
            "end": int(block["end"]),
            "n": int(block["count"]),
            "wins": int(block["raw_wins"]),
            "probability": _round(block["wins"] / block["weight"]),
        }
        for block in blocks
    ]
    return values, blocks_out


def _counts_for_rows(rows: Sequence[Mapping[str, Any]], total_max: int) -> Tuple[Dict[int, List[int]], float]:
    counts: Dict[int, List[int]] = {score: [0, 0] for score in range(total_max + 1)}
    wins = 0
    decided_n = 0
    for row in rows:
        outcome = str(row.get("outcome") or "")
        if outcome not in ("win", "loss"):
            continue
        score = row.get("_v2_score")
        if score is None:
            continue
        score = int(score)
        if not 0 <= score <= total_max:
            continue
        if outcome == "win":
            counts[score][0] += 1
            wins += 1
        else:
            counts[score][1] += 1
        decided_n += 1
    prior_mean = wins / decided_n if decided_n else 0.5
    return counts, float(prior_mean)


def _fit_day_blocked_table(
    scored_discovery: Sequence[Mapping[str, Any]],
    total_max: int,
) -> Tuple[Dict[str, float], Dict[str, Any]]:
    """Fit the shared table by day-blocked out-of-fold Beta-Binomial PAVA.

    For each discovery day the fold table is fit on the other days. The final
    probability for score ``s`` is the mean out-of-fold prediction over all
    discovery rows scoring ``s``; monotonicity is enforced with weighted PAVA.
    """
    days = sorted({str(row.get("day") or "unknown") for row in scored_discovery})
    fold_tables: Dict[str, Dict[str, float]] = {}
    fold_prior: Dict[str, float] = {}
    for day in days:
        training = [
            row
            for row in scored_discovery
            if str(row.get("day") or "unknown") != day
        ]
        counts, prior_mean = _counts_for_rows(training, total_max)
        fold_prior[day] = prior_mean
        fold_tables[day], _ = _pava_from_counts(
            counts,
            total_max=total_max,
            prior_mean=prior_mean,
        )
    fold_blocks: Dict[str, Any] = {}
    for day in days:
        training = [
            row
            for row in scored_discovery
            if str(row.get("day") or "unknown") != day
        ]
        counts, prior_mean = _counts_for_rows(training, total_max)
        _, blocks = _pava_from_counts(
            counts, total_max=total_max, prior_mean=prior_mean
        )
        fold_blocks[day] = {
            "prior_mean": _round(prior_mean),
            "blocks": blocks,
        }

    oof_sum = {score: 0.0 for score in range(total_max + 1)}
    oof_n = {score: 0 for score in range(total_max + 1)}
    oof_by_score: Dict[int, Dict[str, Any]] = {
        score: {"n": 0, "wins": 0, "sum_predicted": 0.0}
        for score in range(total_max + 1)
    }
    oof_predicted: List[float] = []
    oof_outcomes: List[int] = []
    for row in scored_discovery:
        outcome = str(row.get("outcome") or "")
        if outcome not in ("win", "loss"):
            continue
        day = str(row.get("day") or "unknown")
        score = int(row["_v2_score"])
        prediction = float(fold_tables[day][str(score)])
        y = 1 if outcome == "win" else 0
        oof_predicted.append(prediction)
        oof_outcomes.append(y)
        oof_sum[score] += prediction
        oof_n[score] += 1
        bucket = oof_by_score[score]
        bucket["n"] += 1
        bucket["wins"] += y
        bucket["sum_predicted"] += prediction
    n_oof = len(oof_outcomes)
    brier = (
        sum((p - y) ** 2 for p, y in zip(oof_predicted, oof_outcomes)) / n_oof
        if n_oof
        else None
    )
    logloss = (
        -sum(
            y * math.log(max(p, 1e-9))
            + (1 - y) * math.log(max(1 - p, 1e-9))
            for p, y in zip(oof_predicted, oof_outcomes)
        )
        / n_oof
        if n_oof
        else None
    )

    full_counts, full_prior = _counts_for_rows(scored_discovery, total_max)
    full_smoothed, _ = _pava_from_counts(
        full_counts, total_max=total_max, prior_mean=full_prior
    )
    # OOF values then weighted PAVA to guarantee monotone non-decreasing table.
    mean_values = {
        score: (oof_sum[score] / oof_n[score]) if oof_n[score] else float(full_smoothed[str(score)])
        for score in range(total_max + 1)
    }
    weights = {score: oof_n[score] for score in range(total_max + 1)}
    blocks: List[Dict[str, float]] = []
    for score in range(total_max + 1):
        weight = float(weights[score]) if weights[score] > 0 else 1.0
        blocks.append(
            {
                "start": float(score),
                "end": float(score),
                "sum": float(mean_values[score]) * weight,
                "weight": weight,
            }
        )
        while len(blocks) >= 2:
            left = blocks[-2]
            right = blocks[-1]
            if left["sum"] / left["weight"] <= right["sum"] / right["weight"] + 1e-12:
                break
            blocks[-2:] = [
                {
                    "start": left["start"],
                    "end": right["end"],
                    "sum": left["sum"] + right["sum"],
                    "weight": left["weight"] + right["weight"],
                }
            ]
    final_table: Dict[str, float] = {}
    for block in blocks:
        value = block["sum"] / block["weight"]
        for score in range(int(block["start"]), int(block["end"]) + 1):
            final_table[str(score)] = _round(value)

    scores_meta: Dict[str, Any] = {}
    for score in range(total_max + 1):
        wins, losses = full_counts[score]
        n = wins + losses
        prior = full_prior * TABLE_PRIOR_STRENGTH + wins
        denom = TABLE_PRIOR_STRENGTH + n
        bucket = oof_by_score[score]
        scores_meta[str(score)] = {
            "n": n,
            "wins": wins,
            "losses": losses,
            "raw_win_rate": _round(wins / n) if n else None,
            "in_sample_smoothed_probability": _round(prior / denom),
            "oof_n": bucket["n"],
            "oof_wins": bucket["wins"],
            "oof_mean_predicted": (
                _round(bucket["sum_predicted"] / bucket["n"]) if bucket["n"] else None
            ),
            "probabilities_by_total": final_table[str(score)],
        }
    derivation = {
        "method": "day_blocked_oof_beta_binomial_pava_monotone",
        "prior_mean": _round(full_prior),
        "prior_strength": TABLE_PRIOR_STRENGTH,
        "fold_priors": {day: _round(value) for day, value in fold_prior.items()},
        "fold_blocks": fold_blocks,
        "scores": scores_meta,
        "day_blocked_oof": {
            "days": days,
            "n": n_oof,
            "wins": sum(oof_outcomes),
            "brier": None if brier is None else _round(brier),
            "logloss": None if logloss is None else _round(logloss),
        },
    }
    return final_table, derivation


def _policy_vetoes() -> List[Dict[str, Any]]:
    if not POLICY_PATH.is_file():
        return []
    try:
        payload = json.loads(POLICY_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return list(payload.get("vetoes") or [])


def _match_and_veto(
    row: Mapping[str, Any],
    playbooks: Sequence[Mapping[str, Any]],
    policy_vetoes: Sequence[Mapping[str, Any]],
) -> Tuple[Optional[Mapping[str, Any]], List[str]]:
    for playbook in playbooks:
        if not match_playbook(row, playbook, global_vetoes=GLOBAL_VETOES)[0]:
            continue
        hits = evaluate_vetoes(row, policy_vetoes)
        return playbook, hits
    return None, []


def _evaluate_rows(
    rows: Sequence[Mapping[str, Any]],
    scorecard: Mapping[str, Any],
    playbooks: Sequence[Mapping[str, Any]],
    policy_vetoes: Sequence[Mapping[str, Any]],
) -> Dict[str, Any]:
    predicted: List[float] = []
    outcomes: List[int] = []
    by_family: Dict[str, Dict[str, Any]] = {}
    matched_any = 0
    vetoed_any = 0
    for row in rows:
        if row.get("outcome") not in ("win", "loss"):
            continue
        playbook, policy_hits = _match_and_veto(row, playbooks, policy_vetoes)
        if playbook is None:
            continue
        matched_any += 1
        if policy_hits:
            vetoed_any += 1
            continue
        scored = score_candidate_v2(row, playbook, scorecard)
        p = float(scored["probability"])
        y = 1 if row.get("outcome") == "win" else 0
        predicted.append(p)
        outcomes.append(y)
        family = str(playbook.get("id"))
        bucket = by_family.setdefault(
            family,
            {
                "n": 0,
                "wins": 0,
                "pred_sum": 0.0,
                "brier_sum": 0.0,
                "total_score_sum": 0.0,
                "effective_score_sum": 0.0,
            },
        )
        bucket["n"] += 1
        bucket["wins"] += y
        bucket["pred_sum"] += p
        bucket["brier_sum"] += (p - y) ** 2
        bucket["total_score_sum"] += int(scored["total_score"])
        bucket["effective_score_sum"] += int(scored["effective_score"])
    n = len(outcomes)
    wins = sum(outcomes)
    win_rate = wins / n if n else None
    ev = win_rate * PAYOUT - (1.0 - win_rate) if win_rate is not None else None
    brier = (
        sum((p - y) ** 2 for p, y in zip(predicted, outcomes)) / n
        if n
        else None
    )
    logloss = (
        -sum(
            y * math.log(max(p, 1e-9))
            + (1 - y) * math.log(max(1 - p, 1e-9))
            for p, y in zip(predicted, outcomes)
        )
        / n
        if n
        else None
    )
    mean_pred = sum(predicted) / n if n else None
    family_metrics: Dict[str, Any] = {}
    for family, bucket in sorted(by_family.items()):
        count = bucket["n"]
        family_wins = bucket["wins"]
        wr = family_wins / count if count else None
        family_metrics[family] = {
            "n": count,
            "wins": family_wins,
            "win_rate": None if wr is None else _round(wr),
            "ev": None if wr is None else _round(wr * PAYOUT - (1.0 - wr)),
            "mean_predicted": _round(bucket["pred_sum"] / count),
            "brier": _round(bucket["brier_sum"] / count),
            "mean_total_score": _round(bucket["total_score_sum"] / count),
            "mean_effective_score": _round(bucket["effective_score_sum"] / count),
        }
    return {
        "n": n,
        "wins": wins,
        "win_rate": None if win_rate is None else _round(win_rate),
        "ev": None if ev is None else _round(ev),
        "mean_predicted": None if mean_pred is None else _round(mean_pred),
        "brier": None if brier is None else _round(brier),
        "logloss": None if logloss is None else _round(logloss),
        "matched_rows": matched_any,
        "vetoed_rows": vetoed_any,
        "by_family": family_metrics,
    }


def _derive_global_bands(
    scorecard: Mapping[str, Any],
    scored_discovery: Sequence[Mapping[str, Any]],
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Derive the global eight-band fallback and record its derivation."""
    table = (scorecard.get("calibration") or {}).get("probabilities_by_total") or {}
    table_values = [float(table[str(score)]) for score in range(int(scorecard["total_max_score"]) + 1)]
    probabilities = sorted(
        float(table[str(int(row["_v2_score"]))]) for row in scored_discovery
    )
    quantiles_meta: List[Dict[str, Any]] = []
    for index, quantile in enumerate(BAND_QUANTILES):
        if probabilities:
            raw = probabilities[
                min(len(probabilities) - 1, int(quantile * (len(probabilities) - 1)))
            ]
        else:
            raw = BREAKEVEN
        quantiles_meta.append(
            {
                "band": CANONICAL_BAND_IDS[index + 1],
                "quantile": quantile,
                "raw_table_probability": _round(raw),
                "floor": GLOBAL_ACTION_FLOORS[index],
            }
        )
    bands = []
    for index, (band_id, admission, cap) in enumerate(CANONICAL_BAND_SPECS):
        minimum = 0.0 if index == 0 else float(GLOBAL_ACTION_FLOORS[index - 1])
        bands.append(
            {
                "id": band_id,
                "min_probability": minimum,
                "admission": admission,
                "cap": float(cap),
            }
        )
    derivation = {
        "source_split": "discovery",
        "source_provenance": "synthetic_5s",
        "basis": "breakeven_anchored_global_ladder_with_v2_table_quantile_audit",
        "payout_rate": PAYOUT,
        "breakeven": _round(BREAKEVEN),
        "table_min_probability": _round(min(table_values)),
        "table_max_probability": _round(max(table_values)),
        "table_reaches_breakeven": bool(max(table_values) >= BREAKEVEN),
        "table_probabilities_by_total": table,
        "quantiles": list(BAND_QUANTILES),
        "quantile_audit": quantiles_meta,
        "floor_resolution": (
            "gold v2 calibration table max is below break-even; action floors "
            "use the canonical break-even-anchored healthy ladder above the table"
            if max(table_values) < BREAKEVEN
            else "action floors derived from break-even and v2 table quantiles"
        ),
        "canonical_caps": {
            band_id: float(cap) for band_id, _admission, cap in CANONICAL_BAND_SPECS
        },
        "canonical_admissions": {
            band_id: admission for band_id, admission, _cap in CANONICAL_BAND_SPECS
        },
    }
    return validate_v2_band_table(bands), derivation


def _component_fields(spec: Any, out: List[str]) -> None:
    if not isinstance(spec, Mapping):
        return
    if "field" in spec:
        out.append(str(spec["field"]))
    for key in ("all", "any"):
        for item in spec.get(key) or ():
            _component_fields(item, out)
    if "not" in spec:
        _component_fields(spec.get("not"), out)


def _worked_example(
    scored_discovery: Sequence[Mapping[str, Any]],
    scorecard: Mapping[str, Any],
    playbooks: Sequence[Mapping[str, Any]],
    bands: Sequence[Mapping[str, Any]],
    policy_vetoes: Sequence[Mapping[str, Any]],
) -> Optional[Dict[str, Any]]:
    fields: List[str] = ["event_id", "reading", "direction", "trigger_level"]
    for axis in scorecard.get("axes") or ():
        for component in axis.get("components") or ():
            _component_fields(component.get("when"), fields)
    fields = list(dict.fromkeys(fields))
    for row in scored_discovery:
        playbook, policy_hits = _match_and_veto(row, playbooks, policy_vetoes)
        if playbook is None or policy_hits:
            continue
        scored = score_candidate_v2(row, playbook, scorecard)
        probability = float(scored["probability"])
        band = bands[0]
        for candidate in bands:
            if probability >= float(candidate["min_probability"]):
                band = candidate
        return {
            "description": (
                "Worked v2 manual calculation: evaluate components -> sum axis "
                "points -> add playbook integer offset -> look up shared "
                "probability table -> classify canonical 8-band table."
            ),
            "playbook_id": playbook["id"],
            "score_offset": int(scored["score_offset"]),
            "input_fields": {field: row.get(field) for field in fields},
            "scorecard": scored,
            "axis_total": scored["total_score"],
            "effective_score": scored["effective_score"],
            "probability_by_effective_score": (
                scorecard["calibration"]["probabilities_by_total"].get(
                    str(scored["effective_score"])
                )
            ),
            "probability": scored["probability"],
            "band": {
                "id": band["id"],
                "min_probability": band["min_probability"],
                "admission": band["admission"],
                "cap": band["cap"],
            },
            "score_cutoffs": band_score_cutoffs(scorecard, playbook, bands),
        }
    return None


def build_v2_bundle(
    parquet_path: Path = PARQUET,
    *,
    write: bool = True,
    update_policy: bool = True,
    force: bool = False,
) -> Dict[str, Any]:
    import pandas as pd

    frame = pd.read_parquet(parquet_path)
    records = frame.to_dict("records")
    discovery = [row for row in records if row.get("split") == "discovery"]
    holdout = [row for row in records if row.get("split") == "holdout"]
    live = [row for row in records if row.get("split") == "live_validation"]
    if not discovery:
        raise ValueError("gold discovery parquet has no discovery rows")

    axes = scorecard_axes()
    total_max = sum(int(axis["max_score"]) for axis in axes)
    base_scorecard = {
        "schema_version": SCORECARD_SCHEMA_VERSION,
        "scorecard_id": SCORECARD_ID,
        "scorecard_version": SCORECARD_VERSION,
        "playbook_id": PLAYBOOK_ID,
        "playbook_version": "v2",
        "payout_rate": PAYOUT,
        "breakeven": _round(BREAKEVEN),
        "total_max_score": total_max,
        "axes": axes,
    }
    # Precompute each discovery row's total score once.
    scored_discovery: List[Dict[str, Any]] = []
    for row in discovery:
        scored = score_axes_v2(row, {"axes": axes})
        enriched = dict(row)
        enriched["_v2_score"] = int(scored["total_score"])
        scored_discovery.append(enriched)

    final_table, table_derivation = _fit_day_blocked_table(
        scored_discovery, total_max
    )
    oof = table_derivation["day_blocked_oof"]
    calibration = {
        "type": "score_probability_table",
        "calibration_id": f"{SCORECARD_ID}-{SCORECARD_VERSION}-calibration",
        "payout_rate": PAYOUT,
        "breakeven": _round(BREAKEVEN),
        "score_min": 0,
        "score_max": total_max,
        "probabilities_by_total": final_table,
        "smoothing": {
            "method": "beta_binomial_pava_monotone_day_blocked_oof",
            "prior_mean": "discovery_decided_win_rate",
            "prior_strength": TABLE_PRIOR_STRENGTH,
        },
        "derivation": {
            "source_split": "discovery",
            "source_provenance": "synthetic_5s",
            "source_days": sorted(
                {str(row.get("day") or "unknown") for row in scored_discovery}
            ),
            "day_blocked_oof": oof,
            "table_fit": table_derivation,
        },
    }
    scorecard = {**base_scorecard, "calibration": calibration}

    policy_vetoes = _policy_vetoes()
    templates = sorted(
        playbook_templates(),
        key=lambda item: (int(item.get("priority", 999) or 999), str(item.get("id") or "")),
    )
    fold_tables: Dict[str, Dict[str, float]] = {}
    days = sorted({str(row.get("day") or "unknown") for row in scored_discovery})
    for day in days:
        training = [
            row
            for row in scored_discovery
            if str(row.get("day") or "unknown") != day
        ]
        counts, prior_mean = _counts_for_rows(training, total_max)
        fold_tables[day], _ = _pava_from_counts(
            counts, total_max=total_max, prior_mean=prior_mean
        )

    playbooks_out: List[Dict[str, Any]] = []
    offsets_meta: Dict[str, Any] = {}
    for template in templates:
        playbook_id = str(template["id"])
        rows: List[Tuple[str, int, int]] = []
        for row in scored_discovery:
            if row.get("outcome") not in ("win", "loss"):
                continue
            if not match_playbook(row, template, global_vetoes=GLOBAL_VETOES)[0]:
                continue
            rows.append(
                (
                    str(row.get("day") or "unknown"),
                    int(row["_v2_score"]),
                    1 if row.get("outcome") == "win" else 0,
                )
            )
        best_offset = 0
        best_score_key = None
        offset_evals = []
        if len(rows) >= 50:
            for offset in range(-3, 4):
                brier_terms = []
                logloss_terms = []
                for day, score, y in rows:
                    table = fold_tables.get(day) or final_table
                    eff = max(0, min(total_max, score + offset))
                    p = float(table[str(eff)])
                    brier_terms.append((p - y) ** 2)
                    logloss_terms.append(
                        -(
                            y * math.log(max(p, 1e-9))
                            + (1 - y) * math.log(max(1 - p, 1e-9))
                        )
                    )
                brier = sum(brier_terms) / len(brier_terms)
                logloss = sum(logloss_terms) / len(logloss_terms)
                key = (brier, abs(offset), offset)
                offset_evals.append(
                    {
                        "offset": offset,
                        "brier": _round(brier),
                        "logloss": _round(logloss),
                    }
                )
                if best_score_key is None or key < best_score_key:
                    best_score_key = key
                    best_offset = int(offset)
        offsets_meta[playbook_id] = {
            "n_discovery_matched": len(rows),
            "wins": sum(y for _, _, y in rows),
            "score_offset": best_offset,
            "offset_selection": "min_day_blocked_oof_brier_clamped_to_+-3",
            "candidates": offset_evals,
        }
        playbooks_out.append(
            {
                "id": playbook_id,
                "name": template.get("name"),
                "description": template.get("description"),
                "priority": int(template.get("priority", 999) or 999),
                "status": "production",
                "confidence": "low",
                "status_basis": "owner_hard_cut_production",
                "dna": dict(template.get("dna") or {}),
                "match": dict(template.get("match") or {}),
                "vetoes": [dict(v) for v in (template.get("vetoes") or ())],
                "required_evidence": dict(template.get("required_evidence") or {}),
                "invalidation": template.get("invalidation"),
                "scorecard_ref": {
                    "scorecard_id": SCORECARD_ID,
                    "scorecard_version": SCORECARD_VERSION,
                    "profile": playbook_id,
                },
                "score_offset": best_offset,
                "score_offset_derivation": offsets_meta[playbook_id],
            }
        )

    created_at = _now_iso()
    playbook_payload = {
        "schema_version": "2.0.0",
        "playbook_id": PLAYBOOK_ID,
        "version": "v2",
        "status": "production",
        "created_at": created_at,
        "frozen_at": created_at,
        "payout_rate": PAYOUT,
        "breakeven": _round(BREAKEVEN),
        "context_card_schema_version": "1.1.0",
        "policy_version": POLICY_VERSION,
        "asset_scope": list(ASSETS),
        "scorecard_ref": {
            "scorecard_id": SCORECARD_ID,
            "scorecard_version": SCORECARD_VERSION,
        },
        "bands_ref": {
            "bands_id": BANDS_ID,
            "bands_version": BANDS_VERSION,
        },
        "global_vetoes": GLOBAL_VETOES,
        "playbooks": playbooks_out,
        "excluded": [],
        "provenance": {
            "calibration_source": (
                "gold discovery Dec 7-10 synthetic_5s day-blocked OOF"
            ),
            "evaluation_splits": date_ranges(),
            "gold_discovery_rows": len(discovery),
            "gold_holdout_rows": len(holdout),
            "gold_live_validation_rows": len(live),
        },
    }
    evaluation = {
        "discovery_in_sample": _evaluate_rows(
            discovery, scorecard, playbooks_out, policy_vetoes
        ),
        "holdout": _evaluate_rows(holdout, scorecard, playbooks_out, policy_vetoes),
        "live_validation": _evaluate_rows(
            live, scorecard, playbooks_out, policy_vetoes
        ),
    }
    for playbook in playbooks_out:
        playbook["evidence"] = {
            "discovery_in_sample": evaluation["discovery_in_sample"][
                "by_family"
            ].get(str(playbook["id"])),
            "holdout": evaluation["holdout"]["by_family"].get(str(playbook["id"])),
            "live_validation": evaluation["live_validation"]["by_family"].get(
                str(playbook["id"])
            ),
        }
    bands, band_derivation = _derive_global_bands(scorecard, scored_discovery)
    bands_payload = {
        "schema_version": BANDS_V2_SCHEMA_VERSION,
        "bands_id": BANDS_ID,
        "version": BANDS_VERSION,
        "canonical_ids": list(CANONICAL_BAND_IDS),
        "bands": bands,
        "derivation": band_derivation,
    }
    score_cutoffs = {
        pb["id"]: band_score_cutoffs(scorecard, pb, bands) for pb in playbooks_out
    }
    report: Dict[str, Any] = {
        "created_at": created_at,
        "parquet": str(parquet_path),
        "payout": PAYOUT,
        "breakeven": _round(BREAKEVEN),
        "splits": {
            "discovery": len(discovery),
            "holdout": len(holdout),
            "live_validation": len(live),
        },
        "scorecard": scorecard,
        "playbook": playbook_payload,
        "bands": bands_payload,
        "evaluation": evaluation,
        "offset_derivation": offsets_meta,
        "band_score_cutoffs": score_cutoffs,
    }
    bundle_paths: Dict[str, Path] = {}
    if write:
        if BUNDLE_ROOT.exists() and not force:
            raise ValueError(
                f"refusing to overwrite frozen v2 bundle: {BUNDLE_ROOT}; pass --force"
            )
        if BUNDLE_ROOT.exists() and force:
            shutil.rmtree(BUNDLE_ROOT)
        BUNDLE_ROOT.mkdir(parents=True, exist_ok=True)
        bundle_paths = {
            "playbook": BUNDLE_ROOT / "playbook.json",
            "scorecard": BUNDLE_ROOT / "scorecard.json",
            "bands": BUNDLE_ROOT / "bands.json",
            "manifest": BUNDLE_ROOT / "manifest.json",
        }
        _write_json(bundle_paths["bands"], bands_payload)
        bands_sha = _sha256(bundle_paths["bands"])
        calibration["calibration_sha256"] = hashlib.sha256(
            json.dumps(final_table, sort_keys=True, separators=(",", ":")).encode(
                "utf-8"
            )
        ).hexdigest()
        scorecard["band_reference"] = {
            "bands_id": BANDS_ID,
            "bands_version": BANDS_VERSION,
            "bands_sha256": bands_sha,
        }
        _write_json(bundle_paths["scorecard"], scorecard)
        _write_json(bundle_paths["playbook"], playbook_payload)
        playbook_sha = _sha256(bundle_paths["playbook"])
        scorecard_sha = _sha256(bundle_paths["scorecard"])
        manifest = {
            "schema_version": "2.0.0",
            "tool_version": "2.0.0",
            "version": "v2",
            "playbook_id": PLAYBOOK_ID,
            "status": "production",
            "created_at": created_at,
            "frozen_at": created_at,
            "playbook_sha256": playbook_sha,
            "scorecard_sha256": scorecard_sha,
            "bands_sha256": bands_sha,
            "scorecard_schema_version": SCORECARD_SCHEMA_VERSION,
            "bands_schema_version": BANDS_V2_SCHEMA_VERSION,
            "bands_id": BANDS_ID,
            "bands_version": BANDS_VERSION,
            "calibration_source": "gold_discovery_day_blocked_oof",
            "payout_rate": PAYOUT,
            "breakeven": _round(BREAKEVEN),
            "context_card_schema_version": "1.1.0",
            "allow_statuses": ["production"],
            "playbooks": [
                {
                    "id": pb["id"],
                    "status": pb["status"],
                    "score_offset": pb["score_offset"],
                }
                for pb in playbooks_out
            ],
            "status_counts": {"production": len(playbooks_out)},
        }
        _write_json(bundle_paths["manifest"], manifest)
        example = _worked_example(
            scored_discovery, scorecard, playbooks_out, bands, policy_vetoes
        )
        if example is not None:
            example_path = BUNDLE_ROOT / "examples" / "worked_example.json"
            _write_json(example_path, example)
            bundle_paths["worked_example"] = example_path
        if update_policy and POLICY_PATH.is_file():
            policy = json.loads(POLICY_PATH.read_text(encoding="utf-8"))
            policy["schema_version"] = POLICY_SCHEMA_VERSION
            policy["policy_version"] = POLICY_VERSION
            policy["description"] = (
                "Matcher-policy overlay for v2: derived discretionary features, "
                "extra vetoes, conviction weights and the canonical 8-band "
                "probability fallback. The frozen scorecard/playbook are never "
                "edited by this policy."
            )
            policy["probability_bands"] = bands
            policy["bands_ref"] = {
                "bands_id": BANDS_ID,
                "bands_version": BANDS_VERSION,
                "bands_sha256": bands_sha,
            }
            sizing_weights = dict(policy.get("sizing_axis_weights") or {})
            sizing_weights.pop("risk_expectancy", None)
            if sizing_weights:
                policy["sizing_axis_weights"] = sizing_weights
            _write_json(POLICY_PATH, policy)
        REPORT_ROOT.mkdir(parents=True, exist_ok=True)
        (REPORT_ROOT / "playbook_v2_report.json").write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        (REPORT_ROOT / "playbook_v2_report.md").write_text(
            render_v2_report(report), encoding="utf-8"
        )
        report["bundle_paths"] = {
            key: str(value) for key, value in bundle_paths.items()
        }
    return report


def render_v2_report(report: Mapping[str, Any]) -> str:
    scorecard = report["scorecard"]
    calibration = scorecard["calibration"]
    bands = report["bands"]["bands"]
    lines = [
        "# Playbook v2 build report - gold",
        "",
        f"Source: `{report['parquet']}`; payout {report['payout']}, break-even {report['breakeven']}.",
        f"Discovery {report['splits']['discovery']} rows; holdout {report['splits']['holdout']}; live {report['splits']['live_validation']}.",
        "",
        "v2 hard cut: deterministic integer points -> shared calibration table -> "
        "playbook integer score offset -> canonical 8-band table. No risk_expectancy "
        "input in the score; EV/edge are computed after probability.",
        "",
        "## Scorecard axes",
        "",
        "| Axis | Max | Components |",
        "|---|---:|---|",
    ]
    for axis in scorecard["axes"]:
        lines.append(
            f"| {axis['id']} | {axis['max_score']} | "
            f"{', '.join(c['id'] for c in axis['components'])} |"
        )
    lines.extend(
        [
            "",
            "## Calibration lookup table (day-blocked OOF Beta-Binomial + PAVA)",
            "",
            "| Total score | N | Raw win% | OOF mean predicted | Frozen P(win) |",
            "|---:|---:|---:|---:|---:|",
        ]
    )
    for score, entry in sorted(
        calibration["derivation"]["table_fit"]["scores"].items(),
        key=lambda item: int(item[0]),
    ):
        raw = entry.get("raw_win_rate")
        oof = entry.get("oof_mean_predicted")
        lines.append(
            f"| {score} | {entry['n']} | "
            f"{'n/a' if raw is None else f'{raw*100:.2f}%'} | "
            f"{'n/a' if oof is None else f'{oof:.4f}'} | "
            f"{float(entry['probabilities_by_total']):.6f} |"
        )
    oof_meta = calibration["derivation"]["day_blocked_oof"]
    lines.extend(
        [
            "",
            f"Day-blocked OOF discovery: n={oof_meta['n']}, Brier={oof_meta['brier']}, log-loss={oof_meta['logloss']}.",
            "",
            "## Global 8-band fallback",
            "",
            "| Band | Min probability | Admission | Cap |",
            "|---|---:|---|---:|",
        ]
    )
    for band in bands:
        lines.append(
            f"| {band['id']} | {band['min_probability']} | {band['admission']} | {band['cap']} |"
        )
    derivation = report["bands"]["derivation"]
    lines.extend(
        [
            "",
            f"Table range: {derivation['table_min_probability']}..{derivation['table_max_probability']} "
            f"(reaches break-even: {derivation['table_reaches_breakeven']}).",
            f"Floor resolution: {derivation['floor_resolution']}.",
            "",
            "## Evaluation",
            "",
            "| Split | Matched pass N | Win% | Mean predicted | EV | Brier | Log-loss |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for split, metrics in report["evaluation"].items():
        wr = metrics.get("win_rate")
        mp = metrics.get("mean_predicted")
        ev = metrics.get("ev")
        lines.append(
            f"| {split} | {metrics.get('n')} | "
            f"{'n/a' if wr is None else f'{wr*100:.2f}%'} | "
            f"{'n/a' if mp is None else f'{mp*100:.2f}%'} | "
            f"{'n/a' if ev is None else f'{ev:+.4f}'} | "
            f"{metrics.get('brier')} | {metrics.get('logloss')} |"
        )
    lines.extend(
        [
            "",
            "## Playbook offsets and derived band score cutoffs",
            "",
            "| Playbook | Discovery matched n | Score offset | Holdout n | Win% | EV | Live n | Win% | Band score cutoffs |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---|",
        ]
    )
    for playbook_id, entry in sorted(report["offset_derivation"].items()):
        cutoffs = report["band_score_cutoffs"].get(playbook_id) or {}
        by_band = cutoffs.get("by_band") or {}
        cutoff_text = "; ".join(
            f"{band_id}={entry.get('min_total_score') if entry.get('min_total_score') is not None else 'unreachable'}"
            for band_id, entry in by_band.items()
            if band_id != "below_breakeven"
        )
        hold = (report["evaluation"]["holdout"]["by_family"] or {}).get(
            playbook_id
        ) or {}
        live = (report["evaluation"]["live_validation"]["by_family"] or {}).get(
            playbook_id
        ) or {}
        hold_wr = hold.get("win_rate")
        hold_ev = hold.get("ev")
        live_wr = live.get("win_rate")
        hold_wr_text = "n/a" if hold_wr is None else f"{float(hold_wr) * 100:.2f}%"
        live_wr_text = "n/a" if live_wr is None else f"{float(live_wr) * 100:.2f}%"
        ev_text = "n/a" if hold_ev is None else f"{float(hold_ev):+.4f}"
        lines.append(
            f"| {playbook_id} | {entry['n_discovery_matched']} | "
            f"{entry['score_offset']:+d} | {hold.get('n', 0)} | "
            f"{hold_wr_text} | {ev_text} | "
            f"{live.get('n', 0)} | {live_wr_text} | {cutoff_text} |"
        )
    lines.extend(
        [
            "",
            "## Status and caveats",
            "",
            "- Frozen as production by owner hard-cut decision; evidence is reported honestly and does not demonstrate a trading edge.",
            "- The gold v2 calibration table max is below break-even, so the break-even-anchored global fallback denies every gold rubric probability until a manual/trained profile supplies its own 8-band thresholds.",
            "- Existing trained risk profiles were left untouched; they carry no probability_bands and therefore use the global v2 8-band fallback.",
            "- Legacy manual profile files were not edited; the v2 hard cut ignores their old four-band table. New manual profiles will be recreated on the v2 scorecard/table.",
            "- Worked manual calculation: `config/playbooks/v2/examples/worked_example.json`; CLI reproduction: `python -m tools playbook explain --input config/playbooks/v2/examples/worked_example.json`.",
            "- v1 files remain on disk as historical artifacts; runtime requires the v2 schema and 8-band vocabulary (no backward compatibility).",
        ]
    )
    return "\n".join(lines) + "\n"


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build and freeze the v2 playbook/scorecard/8-band bundle."
    )
    parser.add_argument("--parquet", default=str(PARQUET))
    parser.add_argument("--no-write", action="store_true")
    parser.add_argument("--no-policy", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    report = build_v2_bundle(
        Path(args.parquet),
        write=not args.no_write,
        update_policy=not args.no_policy,
        force=args.force,
    )
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(render_v2_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
