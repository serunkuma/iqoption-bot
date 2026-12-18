"""Conservative / balanced / aggressive policy profiles for trained packages.

The trained package remains the single source of the calibrated probability.
A tier profile is a static policy layer on top of it and changes only:

- admission (optional probability and expected-value floors),
- the condition-risk envelope (``condition_risk``),
- the signal cooldown.

The canonical probability-band table, account stake mode, martingale ladder and
position limits are not part of the tier. Tiers are selected at startup through
a pinned risk profile and never switch mid-run.
"""

from __future__ import annotations

import copy
import json
import math
from typing import Any, Dict, List, Mapping, Optional, Sequence

from engines.risk.condition import (
    TRAINED_TIERS,
    validate_trained_tier,
)

#: Discovery-style risk budgets reused from the manual tier search constraints.
TRAINED_TIER_DD = {
    "conservative": 12.0,
    "balanced": 22.0,
    "aggressive": 35.0,
}
TRAINED_TIER_STREAK = {
    "conservative": 5,
    "balanced": 7,
    "aggressive": 9,
}
TRAINED_TIER_COOLDOWN_SECONDS = {
    "conservative": 90.0,
    "balanced": 60.0,
    "aggressive": 45.0,
}
#: Admission floors are anchored to the payout break-even and the package floor.
TRAINED_TIER_ADMISSION_OFFSET = {
    "conservative": 0.030,
    "balanced": 0.015,
    "aggressive": 0.000,
}
#: Tiny numerical slack for rounded break-even / EV comparisons.
ADMISSION_TOLERANCE = 1e-6

STANDARD_TAXONOMY = {
    "fallback": "deepest_supported_parent",
    "levels": [
        ["volatility.state"],
        ["volatility.state", "auction_state.label"],
        ["volatility.state", "auction_state.label", "walk_relation"],
    ],
}


def payout_breakeven(payout: float) -> float:
    value = float(payout)
    if not math.isfinite(value) or not 0.0 < value < 5.0:
        raise ValueError("payout must be a finite value between 0 and 5")
    return 1.0 / (1.0 + value)


def tier_admission_floor(
    payout: float,
    package_threshold: Optional[float],
    tier: str,
) -> float:
    """Return a tier probability floor, never below break-even or package floor."""
    tier_name = validate_trained_tier(tier)
    assert tier_name is not None
    breakeven = payout_breakeven(payout)
    candidate = round(
        breakeven + TRAINED_TIER_ADMISSION_OFFSET[tier_name], 6
    )
    if package_threshold is not None:
        candidate = max(candidate, float(package_threshold))
    return float(candidate)


def _finite(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _support(value: Any) -> Optional[int]:
    number = _finite(value)
    return int(number) if number is not None else None


def _condition_observation(policy: Mapping[str, Any]) -> Mapping[str, Any]:
    derivation = policy.get("derivation")
    return derivation if isinstance(derivation, Mapping) else {}


def _tier_condition_action(
    base_action: str,
    tier: str,
    derivation: Mapping[str, Any],
    *,
    breakeven: float,
) -> str:
    action = base_action if base_action in ("allow", "cautious", "wait") else "allow"
    if tier == "conservative":
        if action == "allow":
            return "cautious"
        return action
    if tier == "aggressive" and action == "cautious":
        win_rate = _finite(derivation.get("win_rate"))
        support = _support(
            derivation.get("decided")
            if derivation.get("decided") is not None
            else derivation.get("n")
        )
        if (
            win_rate is not None
            and win_rate + ADMISSION_TOLERANCE >= breakeven
            and (support is None or support >= 50)
        ):
            return "allow"
    return action


def _tier_condition_policy(
    base_policy: Mapping[str, Any],
    *,
    tier: str,
    floor: float,
    breakeven: float,
) -> Dict[str, Any]:
    policy = copy.deepcopy(dict(base_policy))
    derivation = _condition_observation(base_policy)
    base_action = str(policy.get("action") or "allow").strip().lower()
    action = _tier_condition_action(
        base_action, tier, derivation, breakeven=breakeven
    )
    policy["action"] = action
    policy["allow_martingale"] = bool(policy.get("allow_martingale", False))
    if action in ("allow", "cautious"):
        dd_budget = TRAINED_TIER_DD[tier]
        streak_budget = TRAINED_TIER_STREAK[tier]
        observed_dd = _finite(derivation.get("observed_max_drawdown_usd"))
        observed_streak = _support(derivation.get("observed_max_losing_streak"))
        policy["max_drawdown_usd"] = round(
            max(2.0, min(float(dd_budget), float(math.ceil(observed_dd))))
            if observed_dd is not None
            else float(dd_budget),
            6,
        )
        policy["max_losing_streak"] = int(
            max(2, min(int(streak_budget), int(observed_streak)))
            if observed_streak is not None
            else int(streak_budget)
        )
        if action == "cautious":
            cautious_probability = min(
                0.99, max(breakeven + 0.005, float(floor) + 0.005)
            )
            policy["min_probability"] = round(cautious_probability, 6)
            policy["cooldown_multiplier"] = 2.0
        else:
            policy.pop("min_probability", None)
            policy["cooldown_multiplier"] = 1.0
    return policy


def build_tier_condition_risk(
    base_condition_risk: Optional[Mapping[str, Any]],
    *,
    asset: str,
    tier: str,
    payout: float,
    floor: float,
) -> Dict[str, Any]:
    """Build a tier-specific condition-risk envelope from a base profile."""
    tier_name = validate_trained_tier(tier)
    assert tier_name is not None
    breakeven = payout_breakeven(payout)
    base = copy.deepcopy(dict(base_condition_risk or {}))
    base_default = (
        base.get("default") if isinstance(base.get("default"), Mapping) else {}
    )
    default = copy.deepcopy(dict(base_default)) or {"action": "allow"}
    default_action = str(default.get("action") or "allow").strip().lower()
    if default_action not in ("allow", "cautious", "wait"):
        default_action = "allow"
    default["action"] = default_action
    if default_action in ("allow", "cautious"):
        default["max_drawdown_usd"] = float(TRAINED_TIER_DD[tier_name])
        default["max_losing_streak"] = int(TRAINED_TIER_STREAK[tier_name])
        default.setdefault("allow_martingale", False)
        if default_action == "cautious":
            default["min_probability"] = round(
                min(0.99, max(breakeven + 0.005, floor + 0.005)), 6
            )
            default["cooldown_multiplier"] = 2.0
        else:
            default["cooldown_multiplier"] = 1.0

    base_conditions = (
        base.get("conditions") if isinstance(base.get("conditions"), Mapping) else {}
    )
    conditions: Dict[str, Any] = {}
    for key, raw_policy in sorted(base_conditions.items()):
        if not isinstance(key, str) or not key.strip():
            continue
        if not isinstance(raw_policy, Mapping):
            continue
        conditions[key] = _tier_condition_policy(
            raw_policy,
            tier=tier_name,
            floor=floor,
            breakeven=breakeven,
        )

    state_rules = (
        copy.deepcopy(dict(base.get("state_rules")))
        if isinstance(base.get("state_rules"), Mapping)
        else {}
    )
    recovery = (
        dict(state_rules.get("shadow_recovery"))
        if isinstance(state_rules.get("shadow_recovery"), Mapping)
        else {}
    )
    recovery.setdefault("prior_alpha", 1.0)
    recovery.setdefault("prior_beta", 1.0)
    recovery.setdefault("confidence", 0.8)
    recovery.setdefault("min_shadow_trades", 8)
    recovery["breakeven"] = round(breakeven, 6)
    state_rules.setdefault("breach_action", "wait")
    state_rules.setdefault("reset", ["condition_change", "utc_day_rollover"])
    state_rules["shadow_recovery"] = recovery
    if not state_rules.get("reset"):
        state_rules["reset"] = ["condition_change", "utc_day_rollover"]

    taxonomy = (
        copy.deepcopy(dict(base.get("taxonomy")))
        if isinstance(base.get("taxonomy"), Mapping) and base.get("taxonomy")
        else copy.deepcopy(STANDARD_TAXONOMY)
    )
    payload = {
        "schema_version": str(base.get("schema_version") or "1.0.0"),
        "asset": asset,
        "profile_id": f"{asset}-risk-{tier_name}-v1",
        "default": default,
        "conditions": conditions,
        "state_rules": state_rules,
        "taxonomy": taxonomy,
        "risk_budget": {
            "max_drawdown_usd": float(TRAINED_TIER_DD[tier_name]),
            "max_losing_streak": int(TRAINED_TIER_STREAK[tier_name]),
        },
    }
    if base.get("derivation") is not None:
        payload["derivation"] = copy.deepcopy(base["derivation"])
    return payload


def tier_evaluation(
    rows: Sequence[Mapping[str, Any]],
    *,
    payout: float,
    floor: float,
    min_expected_value: float = 0.0,
) -> Dict[str, Any]:
    """Summarize dataset rows (``probability`` + ``win``) at one tier floor."""
    eligible: List[Mapping[str, Any]] = []
    for row in rows:
        probability = _finite(row.get("probability"))
        if probability is None or probability + ADMISSION_TOLERANCE < floor:
            continue
        expected_value = probability * (1.0 + float(payout)) - 1.0
        if expected_value + ADMISSION_TOLERANCE < float(min_expected_value):
            continue
        eligible.append(row)
    wins = sum(1 for row in eligible if bool(row.get("win")))
    decided = len(eligible)
    win_rate = (wins / decided) if decided else None
    expected_value = (
        round(win_rate * float(payout) - (1.0 - win_rate), 6)
        if win_rate is not None
        else None
    )
    return {
        "candidates": len(rows),
        "passed": decided,
        "coverage": (decided / len(rows)) if rows else 0.0,
        "win_rate": round(win_rate, 6) if win_rate is not None else None,
        "expected_value": expected_value,
        "payout_rate": float(payout),
        "min_probability": float(floor),
        "min_expected_value": float(min_expected_value),
    }


def build_trained_tier_profile(
    *,
    asset: str,
    tier: str,
    payout: float,
    package_threshold: Optional[float],
    base_profile: Optional[Mapping[str, Any]] = None,
    package_manifest: Optional[str] = None,
    package_version: Optional[str] = None,
    evaluation: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Build one static trained tier risk profile payload."""
    tier_name = validate_trained_tier(tier)
    assert tier_name is not None
    payout_value = float(payout)
    breakeven = payout_breakeven(payout_value)
    floor = tier_admission_floor(payout_value, package_threshold, tier_name)
    min_expected_value = 0.0
    cooldown = float(TRAINED_TIER_COOLDOWN_SECONDS[tier_name])
    base = dict(base_profile or {})
    fit_base = (
        dict(base.get("fit_metadata"))
        if isinstance(base.get("fit_metadata"), Mapping)
        else {}
    )
    base_condition = (
        base.get("condition_risk")
        if isinstance(base.get("condition_risk"), Mapping)
        else {}
    )
    condition_risk = build_tier_condition_risk(
        base_condition,
        asset=asset,
        tier=tier_name,
        payout=payout_value,
        floor=floor,
    )
    condition_risk["profile_id"] = f"{asset}-risk-{tier_name}-v1"
    profile_id = f"{asset}-risk-{tier_name}-v1"
    fit_metadata: Dict[str, Any] = {
        **fit_base,
        "asset": asset,
        "profile_id": profile_id,
        "tier": tier_name,
        "payout": payout_value,
        "breakeven": round(breakeven, 6),
        "package_manifest": package_manifest,
        "package_version": package_version,
        "package_filter_threshold": (
            None if package_threshold is None else float(package_threshold)
        ),
        "admission_min_probability": floor,
        "admission_min_expected_value": min_expected_value,
        "signal_cooldown_seconds": cooldown,
        "condition_risk_budget": {
            "max_drawdown_usd": float(TRAINED_TIER_DD[tier_name]),
            "max_losing_streak": int(TRAINED_TIER_STREAK[tier_name]),
        },
        "derivation": "trained_tier_profile_from_package_and_base_risk",
        "source_split": "in_sample_package_evaluation_dataset",
        "note": (
            "Trained tier policy: admission floor, condition-risk envelope, and "
            "signal cooldown only. Package, canonical probability bands, stake "
            "mode, martingale ladder, and position limits are unchanged. "
            "Evaluation metrics are in-sample diagnostics, not holdout/live "
            "evidence."
        ),
    }
    if evaluation is not None:
        fit_metadata["evaluation"] = dict(evaluation)
    return {
        "schema_version": "1.0.0",
        "profile_id": profile_id,
        "asset": asset,
        "tier": tier_name,
        "admission": {
            "min_probability": floor,
            "min_expected_value": min_expected_value,
        },
        "signal_cooldown_seconds": cooldown,
        "condition_risk": condition_risk,
        "fit_metadata": fit_metadata,
    }


def build_all_trained_tier_profiles(
    *,
    asset: str,
    payout: float,
    package_threshold: Optional[float],
    base_profile: Optional[Mapping[str, Any]] = None,
    package_manifest: Optional[str] = None,
    package_version: Optional[str] = None,
    evaluation_rows: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Build all three tier profiles plus a compact comparison report."""
    profiles: Dict[str, Dict[str, Any]] = {}
    report: Dict[str, Dict[str, Any]] = {}
    rows = list(evaluation_rows or [])
    for tier in TRAINED_TIERS:
        floor = tier_admission_floor(payout, package_threshold, tier)
        evaluation = (
            tier_evaluation(
                rows,
                payout=float(payout),
                floor=floor,
                min_expected_value=0.0,
            )
            if rows
            else None
        )
        profiles[tier] = build_trained_tier_profile(
            asset=asset,
            tier=tier,
            payout=payout,
            package_threshold=package_threshold,
            base_profile=base_profile,
            package_manifest=package_manifest,
            package_version=package_version,
            evaluation=evaluation,
        )
        report[tier] = {
            "profile_id": profiles[tier]["profile_id"],
            "admission_min_probability": floor,
            "admission_min_expected_value": 0.0,
            "signal_cooldown_seconds": float(
                TRAINED_TIER_COOLDOWN_SECONDS[tier]
            ),
            "condition_actions": {
                action: sum(
                    1
                    for policy in profiles[tier]["condition_risk"][
                        "conditions"
                    ].values()
                    if str(policy.get("action")) == action
                )
                for action in ("allow", "cautious", "wait")
            },
            "evaluation": evaluation,
        }
    return {
        "asset": asset,
        "payout": float(payout),
        "breakeven": round(payout_breakeven(payout), 6),
        "package_manifest": package_manifest,
        "package_version": package_version,
        "package_filter_threshold": package_threshold,
        "profiles": profiles,
        "report": report,
    }


def profile_json(payload: Mapping[str, Any]) -> str:
    """Deterministic JSON serialization for generated tier profile files."""
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


__all__ = [
    "ADMISSION_TOLERANCE",
    "STANDARD_TAXONOMY",
    "TRAINED_TIER_ADMISSION_OFFSET",
    "TRAINED_TIER_COOLDOWN_SECONDS",
    "TRAINED_TIER_DD",
    "TRAINED_TIER_STREAK",
    "build_all_trained_tier_profiles",
    "build_tier_condition_risk",
    "build_trained_tier_profile",
    "payout_breakeven",
    "profile_json",
    "tier_admission_floor",
    "tier_evaluation",
]
