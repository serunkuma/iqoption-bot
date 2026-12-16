"""V2 manual profile calibration, simulation, search, and validation helpers.

The shared v2 playbook/scorecard is neutral.  Asset-specific probabilities and
family offsets live in the profile ``calibration`` block, fitted on discovery
only with day-blocked out-of-fold evaluation.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import defaultdict, deque
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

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
from engines.signal.event_driven.playbook import (
    evaluate_vetoes,
    match_playbook_dna,
    match_predicate,
)
from engines.signal.event_driven.playbook_matcher import (
    classify_probability_band,
    load_bundle,
    load_matcher_policy,
    probability_admission,
)
from engines.signal.event_driven.scorecard_v2 import (
    CANONICAL_BAND_IDS,
    CANONICAL_BAND_SPECS,
    PROFILE_CALIBRATION_METHOD,
    SCORECARD_V2_SCHEMA_VERSION,
    score_axes_v2,
    family_offset_v2,
    validate_profile_band_table,
    validate_profile_calibration,
)
from tools.manual.offline import (
    GATE_GRID,
    PAYOUT,
    _gate_failures,
    _wilson,
)

ROOT = Path(__file__).resolve().parents[2]
BUNDLE_ROOT = ROOT / "config" / "playbooks" / "v2"
MANUAL_CONFIG_ROOT = ROOT / "config" / "manual"
ANALYSIS_ROOT = ROOT / "data" / "analysis" / "manual"
DEFAULT_PARQUET = ROOT / "data" / "playbooks" / "v1" / "discovery" / "XAUUSD_op.parquet"
SEARCH_POLICY_PATH = MANUAL_CONFIG_ROOT / "search-policy.json"

TABLE_PRIOR_STRENGTH = 20.0
FAMILY_OFFSET_MIN_SUPPORT = 200
FAMILY_OFFSET_MIN_DAYS = 3
FAMILY_OFFSET_MIN_BRIER_GAIN = 0.001
OFFSET_RANGE = tuple(range(-3, 4))

BREAKEVEN = round(1.0 / (1.0 + PAYOUT), 6)
GLOBAL_ACTION_FLOORS = (0.537634, 0.555, 0.570, 0.585, 0.600, 0.620, 0.650)

TIER_RATES = {
    "conservative": (10.0, 15.0),
    "balanced": (12.0, 18.0),
    "aggressive": (12.0, 24.0),
}
TIER_DD = {"conservative": 12.0, "balanced": 22.0, "aggressive": 35.0}
TIER_STREAK = {"conservative": 5, "balanced": 7, "aggressive": 9}
TIER_HOLDOUT_MIN = {"conservative": 220, "balanced": 260, "aggressive": 300}
MIN_OOF_DECIDED = 300
MIN_LIVE_DECIDED_WARNING = 30


def _round(value: Any, digits: int = 6) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return round(number, digits)


def canonical_json_sha(payload: Any) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode(
            "utf-8"
        )
    ).hexdigest()


def load_search_policy(path: Path = SEARCH_POLICY_PATH) -> Dict[str, Any]:
    if not path.is_file():
        raise ValueError(f"missing manual search policy: {path}")
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("manual search policy must be a JSON object")
    return payload


def all_event_families() -> List[str]:
    from engines.signal.event_driven.feature_schema import EVENT_TYPES, READINGS_BY_EVENT

    families: List[str] = []
    for event_id in sorted(EVENT_TYPES):
        for reading in READINGS_BY_EVENT[event_id]:
            families.append(f"{event_id}:{reading}")
    return families


def load_v2_bundle_policy():
    return load_bundle("v2"), load_matcher_policy()


def _match_row(
    row: Mapping[str, Any],
    *,
    playbooks: Sequence[Mapping[str, Any]],
    playbook_payload: Mapping[str, Any],
    policy_vetoes: Sequence[Mapping[str, Any]],
) -> Optional[Mapping[str, Any]]:
    global_vetoes = list(playbook_payload.get("global_vetoes") or [])
    for playbook in playbooks:
        if not match_playbook_dna(row, playbook):
            continue
        if not match_predicate(row, playbook.get("match")):
            continue
        hits = (
            evaluate_vetoes(row, global_vetoes)
            + evaluate_vetoes(row, playbook.get("vetoes") or ())
            + evaluate_vetoes(row, policy_vetoes)
        )
        if hits:
            return None
        return playbook
    return None


def prepare_v2_rows(
    rows: Iterable[Mapping[str, Any]],
    *,
    bundle: Any = None,
    policy: Any = None,
) -> List[Dict[str, Any]]:
    """Match and score rows on the neutral v2 playbook/scorecard."""
    if bundle is None or policy is None:
        bundle, policy = load_v2_bundle_policy()
    playbooks = sorted(
        list(bundle.playbook.get("playbooks") or []),
        key=lambda item: (int(item.get("priority", 999) or 999), str(item.get("id") or "")),
    )
    policy_vetoes = list(policy.payload.get("vetoes") or [])
    prepared: List[Dict[str, Any]] = []
    for raw in rows:
        row = dict(raw)
        playbook = _match_row(
            row,
            playbooks=playbooks,
            playbook_payload=bundle.playbook,
            policy_vetoes=policy_vetoes,
        )
        if playbook is None:
            continue
        axes = score_axes_v2(row, bundle.scorecard)
        row["_v2_playbook_id"] = str(playbook.get("id"))
        row["_v2_total_score"] = int(axes["total_score"])
        row["_v2_total_max"] = int(axes["total_max"])
        row["_v2_outcome_code"] = (
            1
            if row.get("outcome") == "win"
            else 0
            if row.get("outcome") == "loss"
            else 2
            if row.get("outcome") == "draw"
            else -1
        )
        row["_v2_day"] = str(row.get("day") or "")
        row["_v2_timestamp"] = float(row.get("timestamp") or 0.0)
        prepared.append(row)
    return prepared


def active_hours(rows: Sequence[Mapping[str, Any]]) -> float:
    """Active market hours: distinct UTC hour buckets with a tick/candidate."""
    buckets = {
        int(float(row.get("timestamp") or 0.0) // 3600.0)
        for row in rows
        if row.get("timestamp") is not None
    }
    return float(len(buckets))


def _effective(total: int, offset: int, total_max: int) -> int:
    return max(0, min(int(total_max), int(total) + int(offset)))


def _pava_probabilities(
    counts: Mapping[int, Tuple[float, float]],
    *,
    total_max: int,
    prior_mean: float,
    prior_strength: float,
) -> Dict[str, float]:
    blocks: List[Dict[str, float]] = []
    for score in range(total_max + 1):
        wins, losses = counts.get(score, (0.0, 0.0))
        n = wins + losses
        block = {
            "start": float(score),
            "end": float(score),
            "sum": wins + prior_mean * prior_strength,
            "weight": n + prior_strength,
        }
        blocks.append(block)
        while len(blocks) >= 2:
            left, right = blocks[-2], blocks[-1]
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
    table: Dict[str, float] = {}
    for block in blocks:
        value = block["sum"] / block["weight"]
        for score in range(int(block["start"]), int(block["end"]) + 1):
            table[str(score)] = round(float(value), 6)
    return table


def fit_table(
    rows: Sequence[Mapping[str, Any]],
    *,
    offsets: Mapping[str, int],
    total_max: int = 15,
    prior_strength: float = TABLE_PRIOR_STRENGTH,
) -> Tuple[Dict[str, float], Dict[str, Any]]:
    counts: Dict[int, Tuple[float, float]] = defaultdict(lambda: (0.0, 0.0))
    wins_total = losses_total = 0
    for row in rows:
        code = int(row.get("_v2_outcome_code", -1))
        if code not in (0, 1):
            continue
        total = int(row.get("_v2_total_score", 0))
        offset = int(offsets.get(str(row.get("_v2_playbook_id") or ""), 0) or 0)
        effective = _effective(total, offset, total_max)
        wins, losses = counts[effective]
        if code == 1:
            wins += 1
            wins_total += 1
        else:
            losses += 1
            losses_total += 1
        counts[effective] = (wins, losses)
    decided = wins_total + losses_total
    prior_mean = (wins_total / decided) if decided else 0.5
    table = _pava_probabilities(
        counts,
        total_max=total_max,
        prior_mean=prior_mean,
        prior_strength=prior_strength,
    )
    return table, {
        "n": decided,
        "wins": wins_total,
        "losses": losses_total,
        "prior_mean": round(prior_mean, 6),
        "prior_strength": float(prior_strength),
        "scores": {
            str(score): {
                "wins": int(counts.get(score, (0.0, 0.0))[0]),
                "losses": int(counts.get(score, (0.0, 0.0))[1]),
                "probability": table[str(score)],
            }
            for score in range(total_max + 1)
        },
    }


def _family_rows(
    rows: Sequence[Mapping[str, Any]], playbook_id: str
) -> List[Mapping[str, Any]]:
    return [
        row
        for row in rows
        if str(row.get("_v2_playbook_id") or "") == playbook_id
        and int(row.get("_v2_outcome_code", -1)) in (0, 1)
    ]


def _select_family_offsets(
    training: Sequence[Mapping[str, Any]],
    *,
    days: Sequence[str],
    playbook_ids: Sequence[str],
    total_max: int = 15,
    prior_strength: float = TABLE_PRIOR_STRENGTH,
    min_support: int = FAMILY_OFFSET_MIN_SUPPORT,
    min_days: int = FAMILY_OFFSET_MIN_DAYS,
    min_gain: float = FAMILY_OFFSET_MIN_BRIER_GAIN,
) -> Tuple[Dict[str, int], Dict[str, Any]]:
    """Choose profile-local integer family offsets by inner day-blocked OOF Brier."""
    day_list = [str(day) for day in days]
    base_fold_tables: Dict[str, Dict[str, float]] = {}
    for held in day_list:
        train_rows = [
            row for row in training if str(row.get("_v2_day") or "") != held
        ]
        table, _ = fit_table(
            train_rows,
            offsets={},
            total_max=total_max,
            prior_strength=prior_strength,
        )
        base_fold_tables[held] = table
    offsets: Dict[str, int] = {playbook_id: 0 for playbook_id in playbook_ids}
    meta: Dict[str, Any] = {}
    required_days = min(int(min_days), len(day_list))
    for playbook_id in playbook_ids:
        rows = _family_rows(training, playbook_id)
        row_days = {str(row.get("_v2_day") or "") for row in rows}
        support_ok = len(rows) >= int(min_support) and len(row_days) >= required_days
        entry: Dict[str, Any] = {
            "n": len(rows),
            "days": len(row_days),
            "support_required": int(min_support),
            "min_days_required": required_days,
            "supported": bool(support_ok),
            "selected": 0,
            "brier_by_offset": {},
            "min_brier_gain": float(min_gain),
        }
        if not support_ok:
            meta[playbook_id] = entry
            continue
        brier_by_offset: Dict[str, float] = {}
        for offset in OFFSET_RANGE:
            errors: List[float] = []
            for row in rows:
                day = str(row.get("_v2_day") or "")
                table = base_fold_tables.get(day)
                if table is None:
                    continue
                effective = _effective(
                    int(row.get("_v2_total_score", 0)), int(offset), total_max
                )
                p = float(table[str(effective)])
                y = 1.0 if int(row.get("_v2_outcome_code", 0)) == 1 else 0.0
                errors.append((p - y) ** 2)
            if errors:
                brier_by_offset[str(offset)] = round(sum(errors) / len(errors), 8)
        zero_brier = brier_by_offset.get("0")
        supported_offsets = sorted(
            ((offset, value) for offset, value in (
                (int(key), val) for key, val in brier_by_offset.items()
            )),
            key=lambda item: (item[1], abs(item[0]), item[0]),
        )
        selected = 0
        if supported_offsets:
            best_offset, best_brier = supported_offsets[0]
            if (
                best_offset != 0
                and zero_brier is not None
                and zero_brier - best_brier >= float(min_gain)
            ):
                selected = int(best_offset)
        entry["selected"] = int(selected)
        entry["brier_by_offset"] = brier_by_offset
        offsets[playbook_id] = int(selected)
        meta[playbook_id] = entry
    return offsets, meta


def _lookup(table: Mapping[str, Any], effective: int) -> float:
    value = table.get(str(int(effective)))
    if value is None:
        return 0.0
    return max(0.0, min(1.0, float(value)))


def fit_calibration(
    rows: Sequence[Mapping[str, Any]],
    *,
    asset: str,
    playbook_ids: Sequence[str],
    total_max: int = 15,
    prior_strength: float = TABLE_PRIOR_STRENGTH,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Fit asset-specific day-blocked OOF calibration and enrich rows.

    Returns ``(calibration_block, rows_with_oof)``.  Each row receives
    ``_v2_oof_probability`` and ``_v2_oof_effective_score`` from the fold model
    that did not see its day.  The final calibration block is refit on all
    discovery days after offset selection.
    """
    days = sorted(
        {str(row.get("_v2_day") or "") for row in rows if row.get("_v2_day")}
    )
    if not days:
        raise ValueError("calibration requires discovery day labels")
    enriched = [dict(row) for row in rows]
    oof_predictions: Dict[int, float] = {}
    fold_meta: Dict[str, Any] = {}
    for held in days:
        train = [
            row for row in enriched if str(row.get("_v2_day") or "") != held
        ]
        train_days = [day for day in days if day != held]
        fold_offsets, fold_offset_meta = _select_family_offsets(
            train,
            days=train_days,
            playbook_ids=playbook_ids,
            total_max=total_max,
            prior_strength=prior_strength,
        )
        fold_table, fold_table_meta = fit_table(
            train,
            offsets=fold_offsets,
            total_max=total_max,
            prior_strength=prior_strength,
        )
        fold_meta[held] = {
            "offsets": fold_offsets,
            "offset_selection": {
                key: {
                    "n": value.get("n"),
                    "supported": value.get("supported"),
                    "selected": value.get("selected"),
                }
                for key, value in fold_offset_meta.items()
            },
            "table_fit": {
                "n": fold_table_meta.get("n"),
                "wins": fold_table_meta.get("wins"),
                "prior_mean": fold_table_meta.get("prior_mean"),
            },
        }
        for idx, row in enumerate(enriched):
            if str(row.get("_v2_day") or "") != held:
                continue
            playbook_id = str(row.get("_v2_playbook_id") or "")
            offset = int(fold_offsets.get(playbook_id, 0) or 0)
            effective = _effective(
                int(row.get("_v2_total_score", 0)), offset, total_max
            )
            probability = _lookup(fold_table, effective)
            oof_predictions[idx] = probability
            row["_v2_oof_probability"] = round(probability, 6)
            row["_v2_oof_effective_score"] = int(effective)
    # Final offsets/table on all discovery days.
    final_offsets, offset_meta = _select_family_offsets(
        enriched,
        days=days,
        playbook_ids=playbook_ids,
        total_max=total_max,
        prior_strength=prior_strength,
    )
    final_table, final_table_meta = fit_table(
        enriched,
        offsets=final_offsets,
        total_max=total_max,
        prior_strength=prior_strength,
    )
    # OOF metrics.
    errors: List[float] = []
    logloss_terms: List[float] = []
    wins = 0
    n_oof = 0
    for idx, row in enumerate(enriched):
        code = int(row.get("_v2_outcome_code", -1))
        if code not in (0, 1):
            continue
        p = float(oof_predictions.get(idx, 0.5))
        y = 1.0 if code == 1 else 0.0
        errors.append((p - y) ** 2)
        logloss_terms.append(
            -(y * math.log(max(p, 1e-9)) + (1.0 - y) * math.log(max(1.0 - p, 1e-9)))
        )
        wins += int(code == 1)
        n_oof += 1
    oof_metrics = {
        "days": days,
        "n": n_oof,
        "wins": wins,
        "win_rate": round(wins / n_oof, 6) if n_oof else None,
        "brier": round(sum(errors) / len(errors), 6) if errors else None,
        "logloss": (
            round(sum(logloss_terms) / len(logloss_terms), 6)
            if logloss_terms
            else None
        ),
    }
    calibration: Dict[str, Any] = {
        "method": PROFILE_CALIBRATION_METHOD,
        "fitted_on_split": "discovery",
        "fitted_on_asset": str(asset),
        "prior_strength": float(prior_strength),
        "prior_mean": float(final_table_meta.get("prior_mean") or 0.5),
        "probabilities_by_total": final_table,
        "family_offsets": dict(sorted(final_offsets.items())),
        "support": {
            "family_offset_min_support": FAMILY_OFFSET_MIN_SUPPORT,
            "family_offset_min_days": FAMILY_OFFSET_MIN_DAYS,
            "family_offset_min_brier_gain": FAMILY_OFFSET_MIN_BRIER_GAIN,
            "families": offset_meta,
        },
        "day_blocked_oof": {
            **oof_metrics,
            "folds": fold_meta,
            "final_table_fit": {
                "n": final_table_meta.get("n"),
                "wins": final_table_meta.get("wins"),
                "prior_mean": final_table_meta.get("prior_mean"),
                "scores": final_table_meta.get("scores"),
            },
        },
        "derivation": {
            "source_split": "discovery",
            "source_days": days,
            "method": "nested_day_blocked_oof_beta_binomial_pava_plus_family_offsets",
            "prior_strength": float(prior_strength),
        },
        "payout_rate": PAYOUT,
        "breakeven": BREAKEVEN,
    }
    calibration["calibration_id"] = (
        f"{asset}-{PROFILE_CALIBRATION_METHOD}-"
        + hashlib.sha256(
            json.dumps(
                {
                    "probabilities_by_total": final_table,
                    "family_offsets": final_offsets,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()[:12]
    )
    normalized = validate_profile_calibration(calibration)
    normalized["calibration_sha256"] = canonical_json_sha(normalized)
    return normalized, enriched


def profile_probability(
    row: Mapping[str, Any],
    calibration: Mapping[str, Any],
    *,
    use_oof: bool = False,
) -> Tuple[Optional[float], int]:
    if use_oof:
        return (
            _round(row.get("_v2_oof_probability")),
            int(row.get("_v2_oof_effective_score", row.get("_v2_total_score", 0))),
        )
    playbook_id = str(row.get("_v2_playbook_id") or "")
    offset = int((calibration.get("family_offsets") or {}).get(playbook_id, 0) or 0)
    effective = _effective(
        int(row.get("_v2_total_score", 0)), offset, int(row.get("_v2_total_max", 15) or 15)
    )
    table = calibration.get("probabilities_by_total") or {}
    value = table.get(str(effective))
    return (None if value is None else float(value)), effective


def condition_metrics(
    rows: Sequence[Mapping[str, Any]], payout: float = PAYOUT
) -> Dict[str, Dict[str, Any]]:
    grouped: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        if row.get("outcome") not in ("win", "loss"):
            continue
        for key in condition_candidate_keys(condition_facts(row)):
            grouped[key].append(row)
    metrics: Dict[str, Dict[str, Any]] = {}
    for key, subset in grouped.items():
        if len(subset) < 150:
            continue
        ordered = sorted(
            subset,
            key=lambda row: (
                float(row.get("timestamp") or 0.0),
                str(row.get("_v2_playbook_id") or ""),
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


def condition_action_codes(
    rows: Sequence[Mapping[str, Any]], actions: Mapping[str, str]
) -> List[int]:
    codes: List[int] = []
    for row in rows:
        code = 2
        for key in condition_candidate_keys(condition_facts(row)):
            action = actions.get(key)
            if action == "wait":
                code = 0
                break
            if action == "cautious":
                code = 1
                break
        codes.append(code)
    return codes


def condition_policy_v2(
    metrics: Mapping[str, Mapping[str, Any]],
    actions: Mapping[str, str],
    *,
    pmin: float,
    payout: float,
    dd_budget: float,
    streak_budget: int,
    allow_threshold: Optional[float] = None,
    cautious_threshold: Optional[float] = None,
) -> Dict[str, Any]:
    breakeven = 1.0 / (1.0 + payout)
    cautious_probability = min(0.99, max(breakeven + 0.005, float(pmin) + 0.005))
    conditions: Dict[str, Any] = {}
    for key, metric in sorted(metrics.items()):
        action = str(actions.get(key) or "wait")
        policy: Dict[str, Any] = {
            "action": action,
            "allow_martingale": False,
            "cooldown_multiplier": 2.0 if action == "cautious" else 1.0,
            "derivation": dict(metric),
        }
        if action in ("allow", "cautious"):
            policy["max_drawdown_usd"] = round(
                max(2.0, min(float(dd_budget), float(math.ceil(float(metric["observed_max_drawdown_usd"]))))),
                6,
            )
            policy["max_losing_streak"] = int(
                max(2, min(int(streak_budget), int(metric["observed_max_losing_streak"])))
            )
            if action == "cautious":
                policy["min_probability"] = round(cautious_probability, 6)
        conditions[key] = policy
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
            "min_discovery_support": 150,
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


def bands_from_floor(pmin: float = BREAKEVEN) -> List[Dict[str, Any]]:
    """Canonical 8-band table with edge_low_1 at/above break-even."""
    floor = max(float(BREAKEVEN), float(pmin))
    thresholds = [0.0]
    for base in GLOBAL_ACTION_FLOORS:
        thresholds.append(max(float(base), floor))
    # Enforce strictly increasing thresholds; if a raised floor collides,
    # shift subsequent thresholds upward by a small deterministic step.
    for index in range(2, len(thresholds)):
        if thresholds[index] <= thresholds[index - 1]:
            thresholds[index] = min(1.0, thresholds[index - 1] + 0.001)
    # If still not strictly increasing at 1.0, spread from floor to 1.0.
    if any(thresholds[i] <= thresholds[i - 1] for i in range(1, len(thresholds))):
        span = max(0.000001, 1.0 - floor)
        thresholds = [0.0] + [
            round(floor + span * (i - 1) / 6.0, 6) for i in range(1, 7)
        ]
    bands = []
    for index, (band_id, admission, cap) in enumerate(CANONICAL_BAND_SPECS):
        bands.append(
            {
                "id": band_id,
                "min_probability": round(float(thresholds[index]), 6),
                "admission": admission,
                "cap": float(cap),
            }
        )
    return validate_profile_band_table(bands)


def band_derivation_v2(
    pmin: float,
    *,
    payout: float = PAYOUT,
    extra: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    payload = {
        "basis": "canonical_break_even_anchored_8_band_profile_ladder",
        "payout": payout,
        "breakeven": round(1.0 / (1.0 + payout), 6),
        "profile_admission_floor": round(float(pmin), 6),
        "experimental_below_breakeven": False,
        "source_split": "discovery",
        "source_provenance": "synthetic_5s",
    }
    if extra:
        payload.update(dict(extra))
    return payload


def simulate_v2(
    rows: Sequence[Mapping[str, Any]],
    *,
    calibration: Mapping[str, Any],
    bands: Sequence[Mapping[str, Any]],
    gate: Mapping[str, Any],
    cooldown_seconds: float,
    condition_risk: Mapping[str, Any],
    allowed_families: Sequence[str] = (),
    payout: float = PAYOUT,
    use_oof: bool = False,
    hours: Optional[float] = None,
) -> Dict[str, Any]:
    """Sequential one-open-trade simulation matching runtime v2 admission."""
    normalized_calibration = validate_profile_calibration(calibration)
    normalized_bands = validate_profile_band_table(bands)
    allowed = set(str(item) for item in allowed_families) if allowed_families else None
    condition_risk = dict(condition_risk or {})
    ordered = sorted(
        rows,
        key=lambda row: (
            float(row.get("timestamp") or 0.0),
            str(row.get("_v2_playbook_id") or ""),
            str(row.get("reading") or ""),
            str(row.get("direction") or ""),
        ),
    )
    state = new_condition_state()
    pending_shadow: deque = deque()
    pending_realized: deque = deque()
    last_entry: Optional[float] = None
    last_key: Dict[Tuple[int, str], float] = {}
    placed: List[Dict[str, Any]] = []
    condition_stats: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {"candidates": 0, "policy_wait": 0, "cautious": 0, "waiting": 0}
    )
    last_day: Optional[str] = None

    def process_due(timestamp: float) -> None:
        while pending_shadow and float(pending_shadow[0]["expiry"]) <= timestamp:
            pending = pending_shadow.popleft()
            entry = condition_entry(state, pending["key"])
            record_shadow_outcome(entry, pending["outcome"])
        while pending_realized and float(pending_realized[0]["expiry"]) <= timestamp:
            pending = pending_realized.popleft()
            entry = condition_entry(state, pending["key"])
            record_realized_outcome(
                entry,
                pending["outcome"],
                pending["profit"],
                timestamp=timestamp,
                policy=pending["policy"],
            )

    for row in ordered:
        timestamp = float(row.get("timestamp") or 0.0)
        day = str(row.get("day") or "")
        if last_day is not None and day != last_day:
            roll_condition_day(state, timestamp)
        last_day = day
        process_due(timestamp)
        outcome = row.get("outcome")
        resolved = (
            resolve_condition(row, condition_risk)
            if condition_risk
            else {
                "key": "default",
                "facts": {},
                "action": "allow",
                "policy": {},
                "matched": False,
            }
        )
        condition_key = str(resolved.get("key") or "default")
        policy = (
            resolved.get("policy")
            if isinstance(resolved.get("policy"), Mapping)
            else {}
        )
        action = str(resolved.get("action") or "allow")
        entry = condition_entry(state, condition_key)
        waiting, wait_reason, _ = condition_wait_status(entry, resolved, condition_risk)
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
        if allowed is not None:
            family = f"{int(row.get('event_id') or 0)}:{str(row.get('reading') or '')}"
            if family not in allowed:
                continue
        probability, effective = profile_probability(
            row, normalized_calibration, use_oof=use_oof
        )
        if probability is None:
            continue
        band = classify_probability_band(probability, normalized_bands)
        if band is None:
            continue
        admission = str(band.get("admission") or "deny").strip().lower()
        if admission == "deny":
            continue
        if action == "cautious":
            min_probability = policy.get("min_probability")
            if min_probability is not None and probability < float(min_probability):
                continue
            min_expected = policy.get("min_expected_value")
            if min_expected is not None:
                ev = probability * (1.0 + payout) - 1.0
                if ev < float(min_expected):
                    continue
            min_score = policy.get("min_score")
            if min_score is not None and effective < float(min_score):
                continue
        if _gate_failures(row, gate):
            continue
        if last_entry is not None and timestamp - last_entry < 60.0:
            continue
        key = (int(row.get("event_id") or 0), str(row.get("trigger_level") or ""))
        previous = last_key.get(key)
        effective_cooldown = float(cooldown_seconds)
        if action == "cautious":
            effective_cooldown *= max(
                0.0, float(policy.get("cooldown_multiplier", 1.0) or 1.0)
            )
        if previous is not None and timestamp - previous < effective_cooldown:
            continue
        last_entry = timestamp
        last_key[key] = timestamp
        placed.append(
            {
                "asset": str(row.get("asset") or ""),
                "timestamp": timestamp,
                "day": day,
                "family": str(row.get("_v2_playbook_id") or ""),
                "event_id": int(row.get("event_id") or 0),
                "reading": str(row.get("reading") or ""),
                "direction": str(row.get("direction") or ""),
                "outcome": outcome,
                "score": float(effective),
                "probability": round(float(probability), 6),
                "band": str(band.get("id") or ""),
                "cap": float(band.get("cap") or 1.0),
                "condition_key": condition_key,
                "condition_action": action,
            }
        )
        if outcome in ("win", "loss", "draw"):
            profit = payout if outcome == "win" else -1.0 if outcome == "loss" else 0.0
            pending_realized.append(
                {
                    "expiry": timestamp + 60.0,
                    "key": condition_key,
                    "outcome": outcome,
                    "profit": profit,
                    "policy": policy,
                }
            )
    decided_rows = [
        trade for trade in placed if trade.get("outcome") in ("win", "loss")
    ]
    wins = sum(1 for trade in decided_rows if trade.get("outcome") == "win")
    losses = len(decided_rows) - wins
    draws = sum(1 for trade in placed if trade.get("outcome") == "draw")
    win_rate = wins / len(decided_rows) if decided_rows else None
    ev = (win_rate * payout - (1.0 - win_rate)) if win_rate is not None else None
    low, high = _wilson(wins, len(decided_rows))
    ev_lower = (float(low) * payout - (1.0 - float(low))) if low is not None else -9.0
    equity = peak = max_dd = 0.0
    streak = max_streak = 0
    for trade in decided_rows:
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
    for trade in decided_rows:
        for bucket, key in (
            (by_day, str(trade.get("day") or "unknown")),
            (by_family, str(trade.get("family") or "unknown")),
            (by_band, str(trade.get("band") or "unknown")),
        ):
            entry = bucket.setdefault(key, {"n": 0, "wins": 0})
            entry["n"] += 1
            if trade.get("outcome") == "win":
                entry["wins"] += 1

    def finish(bucket: Mapping[str, Mapping[str, int]]) -> Dict[str, Any]:
        return {
            key: {
                "n": entry["n"],
                "wins": entry["wins"],
                "win_rate": round(entry["wins"] / entry["n"], 6) if entry["n"] else None,
                "ev": (
                    round((entry["wins"] / entry["n"]) * payout - (1 - entry["wins"] / entry["n"]), 6)
                    if entry["n"]
                    else None
                ),
            }
            for key, entry in sorted(bucket.items())
        }

    active_hours_value = float(hours) if hours is not None else active_hours(rows)
    trades_per_hour = (
        round(len(placed) / active_hours_value, 4) if active_hours_value > 0 else 0.0
    )
    decided = len(decided_rows)
    return {
        "total_rows": len(rows),
        "trades": len(placed),
        "decided": decided,
        "wins": wins,
        "losses": losses,
        "draws": draws,
        "active_hours": round(active_hours_value, 4),
        "trades_per_hour": trades_per_hour,
        "win_rate": None if win_rate is None else round(win_rate, 6),
        "ev": None if ev is None else round(ev, 6),
        "wilson_low": None if low is None else round(float(low), 6),
        "wilson_high": None if high is None else round(float(high), 6),
        "ev_lower": round(ev_lower, 6),
        "net_at_1": round(equity, 6),
        "max_drawdown": round(max_dd, 6),
        "max_losing_streak": int(max_streak),
        "by_day": finish(by_day),
        "by_family": finish(by_family),
        "by_band": finish(by_band),
        "conditions": dict(sorted(condition_stats.items())),
        "trades_detail": placed,
    }


def make_profile_payload(
    *,
    asset: str,
    tier: str,
    calibration: Mapping[str, Any],
    bands: Sequence[Mapping[str, Any]],
    band_derivation: Mapping[str, Any],
    condition_risk: Mapping[str, Any],
    gate: Mapping[str, Any],
    cooldown_seconds: float,
    fit_metadata: Mapping[str, Any],
    allowed_families: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    return {
        "profile_id": tier,
        "mode": "manual",
        "payout_floor": PAYOUT,
        "expiry_seconds": 60,
        "signal_valid_for_seconds": 8,
        "min_delta_pips": 0.0,
        "signal_cooldown_seconds": float(cooldown_seconds),
        "reentry_chain": "none",
        "context_card": {"gate": dict(gate)},
        "allowed_families": (
            list(allowed_families)
            if allowed_families is not None
            else all_event_families()
        ),
        "calibration": dict(calibration),
        "probability_bands": [dict(band) for band in bands],
        "band_derivation": dict(band_derivation),
        "condition_risk": dict(condition_risk),
        "fit_metadata": {
            "asset": str(asset),
            "profile_id": tier,
            **dict(fit_metadata),
        },
    }


def profile_to_calibration(payload: Mapping[str, Any]):
    from engines.signal.event_driven.calibration import EventDrivenCalibration

    return EventDrivenCalibration.from_mapping(payload)
