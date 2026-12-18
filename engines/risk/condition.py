"""Static condition-aware risk envelope for manual profiles.

A manual profile is pinned once for the run. Its ``condition_risk`` section
maps causal market-condition keys (volatility, auction state, 180s walk side
relation) to one of three static actions: ``allow``, ``cautious`` or ``wait``.
Runtime state may additionally move a condition into a temporary wait after a
realized condition drawdown / losing-streak breach, then recover through
shadow (hypothetical) outcomes. No profile or calibration is ever swapped.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

CONDITION_RISK_SCHEMA_VERSION = "1.0.0"
CONDITION_ACTIONS = ("allow", "cautious", "wait")
TRAINED_TIERS = ("conservative", "balanced", "aggressive")
TRAINED_ADMISSION_KEYS = ("min_probability", "min_expected_value")
CONDITION_KEY_LEVELS = (
    ("volatility.state",),
    ("volatility.state", "auction_state.label"),
    ("volatility.state", "auction_state.label", "walk_relation"),
)


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _finite(value: Any) -> Optional[float]:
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
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "1", "yes"):
            return True
        if text in ("false", "0", "no"):
            return False
        return None
    return bool(value)


def _nested(source: Mapping[str, Any], dotted: str) -> Any:
    if dotted in source:
        return source[dotted]
    node: Any = source
    for part in dotted.split("."):
        if not isinstance(node, Mapping) or part not in node:
            return None
        node = node[part]
    return node


def condition_facts(source: Mapping[str, Any]) -> Dict[str, Any]:
    """Extract condition facts from a nested context card or flat row."""
    volatility = _nested(source, "volatility.state")
    auction = _nested(source, "auction_state.label")
    available = _bool(_nested(source, "tick_walk_180s.available"))
    aligned = _bool(_nested(source, "tick_walk_180s.aligned_with_side"))
    against = _bool(_nested(source, "tick_walk_180s.against_side"))
    if available is False:
        walk_relation = "unavailable"
    elif available is None and aligned is None and against is None:
        walk_relation = "unavailable"
    elif against:
        walk_relation = "against"
    elif aligned:
        walk_relation = "aligned"
    else:
        walk_relation = "ranged"
    return {
        "volatility.state": str(volatility) if volatility is not None else "unknown",
        "auction_state.label": str(auction) if auction is not None else "unknown",
        "walk_relation": walk_relation,
    }


def condition_candidate_keys(facts: Mapping[str, Any]) -> List[str]:
    """Return condition keys from most specific to least specific."""
    keys: List[str] = []
    for level in CONDITION_KEY_LEVELS:
        if "walk_relation" in level and facts.get("walk_relation") == "unavailable":
            continue
        parts = [f"{name}={facts.get(name, 'unknown')}" for name in level]
        keys.append("|".join(parts))
    keys.reverse()
    return keys


def resolve_condition(
    source: Mapping[str, Any],
    condition_risk: Mapping[str, Any],
) -> Dict[str, Any]:
    """Resolve the static condition policy for one candidate/context."""
    facts = condition_facts(source)
    conditions = _mapping(_mapping(condition_risk).get("conditions"))
    keys = condition_candidate_keys(facts)
    for key in keys:
        raw = conditions.get(key)
        if isinstance(raw, Mapping):
            policy = dict(raw)
            action = str(policy.get("action") or "allow").strip().lower()
            if action not in CONDITION_ACTIONS:
                action = "allow"
            return {
                "key": key,
                "facts": facts,
                "action": action,
                "policy": policy,
                "matched": True,
            }
    default = _mapping(condition_risk.get("default"))
    policy = dict(default) if default else {"action": "allow"}
    action = str(policy.get("action") or "allow").strip().lower()
    if action not in CONDITION_ACTIONS:
        action = "allow"
    return {
        "key": keys[0] if keys else "default",
        "facts": facts,
        "action": action,
        "policy": policy,
        "matched": False,
    }


def validate_condition_risk(raw: Any) -> Dict[str, Any]:
    """Validate and normalize the static profile ``condition_risk`` section."""
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError("condition_risk must be a mapping")
    if not raw:
        return {}
    version = str(raw.get("schema_version") or CONDITION_RISK_SCHEMA_VERSION)
    if version != CONDITION_RISK_SCHEMA_VERSION:
        raise ValueError(
            f"unsupported condition_risk schema_version: {version!r}"
        )
    conditions_raw = raw.get("conditions")
    if conditions_raw is not None:
        if not isinstance(conditions_raw, Mapping):
            raise ValueError("condition_risk.conditions must be a mapping")
        for key, policy in conditions_raw.items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError("condition_risk condition key must be non-empty")
            if not isinstance(policy, Mapping):
                raise ValueError(f"condition_risk policy {key!r} must be an object")
            action = str(policy.get("action") or "").strip().lower()
            if action not in CONDITION_ACTIONS:
                raise ValueError(
                    f"condition_risk policy {key!r} action must be allow/cautious/wait"
                )
            for field in ("min_probability", "min_score"):
                value = policy.get(field)
                if value is not None:
                    number = _finite(value)
                    if number is None or not 0.0 <= number <= 1.0:
                        raise ValueError(
                            f"condition_risk policy {key!r} {field} must be 0..1"
                        )
            value = policy.get("min_expected_value")
            if value is not None:
                number = _finite(value)
                if number is None or not -1.0 <= number <= 10.0:
                    raise ValueError(
                        f"condition_risk policy {key!r} min_expected_value must be -1..10"
                    )
            for field in ("cooldown_multiplier",):
                value = policy.get(field)
                if value is not None:
                    number = _finite(value)
                    if number is None or number < 0.0:
                        raise ValueError(
                            f"condition_risk policy {key!r} {field} must be non-negative"
                        )
            value = policy.get("max_drawdown_usd")
            if value is not None:
                number = _finite(value)
                if number is None or number <= 0:
                    raise ValueError(
                        f"condition_risk policy {key!r} max_drawdown_usd must be positive"
                    )
            value = policy.get("max_losing_streak")
            if value is not None:
                if (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(float(value))
                    or float(value) < 1
                ):
                    raise ValueError(
                        f"condition_risk policy {key!r} max_losing_streak must be >= 1"
                    )
            value = policy.get("allow_martingale")
            if value is not None and not isinstance(value, bool):
                raise ValueError(
                    f"condition_risk policy {key!r} allow_martingale must be boolean"
                )
    default = raw.get("default")
    if default is not None:
        if not isinstance(default, Mapping):
            raise ValueError("condition_risk.default must be an object")
        action = str(default.get("action") or "allow").strip().lower()
        if action not in CONDITION_ACTIONS:
            raise ValueError("condition_risk.default action must be allow/cautious/wait")
    state_rules = raw.get("state_rules")
    if state_rules is not None:
        if not isinstance(state_rules, Mapping):
            raise ValueError("condition_risk.state_rules must be an object")
        recovery = state_rules.get("shadow_recovery")
        if recovery is not None:
            if not isinstance(recovery, Mapping):
                raise ValueError(
                    "condition_risk.state_rules.shadow_recovery must be an object"
                )
            confidence = recovery.get("confidence")
            if confidence is not None:
                number = _finite(confidence)
                if number is None or not 0.0 < number < 1.0:
                    raise ValueError(
                        "condition_risk shadow_recovery confidence must be 0..1"
                    )
            for field in ("prior_alpha", "prior_beta"):
                value = recovery.get(field)
                if value is not None:
                    number = _finite(value)
                    if number is None or number <= 0:
                        raise ValueError(
                            f"condition_risk shadow_recovery {field} must be positive"
                        )
            value = recovery.get("min_shadow_trades")
            if value is not None:
                if (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or int(value) < 1
                ):
                    raise ValueError(
                        "condition_risk shadow_recovery min_shadow_trades must be >= 1"
                    )
    return json.loads(json.dumps(dict(raw)))


# ---------------------------------------------------------------------------
# Runtime condition state


def new_condition_state() -> Dict[str, Any]:
    return {"day": None, "conditions": {}}


def roll_condition_day(state: Dict[str, Any], timestamp: float) -> None:
    day = datetime.fromtimestamp(float(timestamp), tz=timezone.utc).strftime("%Y-%m-%d")
    if state.get("day") != day:
        state.clear()
        state["day"] = day
        state["conditions"] = {}


def condition_entry(
    state: Dict[str, Any],
    key: str,
) -> Dict[str, Any]:
    conditions = state.setdefault("conditions", {})
    entry = conditions.get(key)
    if not isinstance(entry, dict):
        entry = {
            "pnl": 0.0,
            "peak": 0.0,
            "drawdown": 0.0,
            "loss_streak": 0,
            "waiting": False,
            "waiting_reason": None,
            "waiting_since": None,
            "shadow_wins": 0,
            "shadow_losses": 0,
            "shadow_trades": 0,
            "recoveries": 0,
            "realized_trades": 0,
        }
        conditions[key] = entry
    return entry


def shadow_posterior_confidence(
    wins: int,
    losses: int,
    breakeven: float,
    *,
    prior_alpha: float = 1.0,
    prior_beta: float = 1.0,
) -> float:
    """Normal-approximation Beta posterior probability that win rate > breakeven."""
    alpha = max(1e-6, float(prior_alpha) + int(wins))
    beta = max(1e-6, float(prior_beta) + int(losses))
    mean = alpha / (alpha + beta)
    variance = (alpha * beta) / (((alpha + beta) ** 2) * (alpha + beta + 1.0))
    if variance <= 0:
        return 1.0 if mean > breakeven else 0.0
    z = (mean - float(breakeven)) / math.sqrt(variance)
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def recovery_rules(condition_risk: Mapping[str, Any]) -> Dict[str, Any]:
    rules = _mapping(_mapping(condition_risk).get("state_rules"))
    recovery = _mapping(rules.get("shadow_recovery"))
    return {
        "prior_alpha": float(recovery.get("prior_alpha", 1.0) or 1.0),
        "prior_beta": float(recovery.get("prior_beta", 1.0) or 1.0),
        "confidence": float(recovery.get("confidence", 0.8) or 0.8),
        "min_shadow_trades": int(recovery.get("min_shadow_trades", 8) or 8),
        "breakeven": float(recovery.get("breakeven", 0.537634) or 0.537634),
    }


def condition_wait_status(
    entry: Dict[str, Any],
    resolved: Mapping[str, Any],
    condition_risk: Mapping[str, Any],
) -> Tuple[bool, Optional[str], Dict[str, Any]]:
    """Return whether a condition is waiting and why, applying recovery."""
    policy = _mapping(resolved.get("policy"))
    action = str(resolved.get("action") or "allow")
    recovery = recovery_rules(condition_risk)
    if entry.get("waiting"):
        reason = entry.get("waiting_reason")
        if str(reason or "").startswith("condition_risk_"):
            if entry.get("shadow_trades", 0) >= recovery["min_shadow_trades"]:
                confidence = shadow_posterior_confidence(
                    int(entry.get("shadow_wins", 0)),
                    int(entry.get("shadow_losses", 0)),
                    recovery["breakeven"],
                    prior_alpha=recovery["prior_alpha"],
                    prior_beta=recovery["prior_beta"],
                )
                if confidence >= recovery["confidence"]:
                    entry["waiting"] = False
                    entry["waiting_reason"] = None
                    entry["waiting_since"] = None
                    entry["loss_streak"] = 0
                    entry["drawdown"] = 0.0
                    entry["peak"] = float(entry.get("pnl", 0.0) or 0.0)
                    entry["shadow_wins"] = 0
                    entry["shadow_losses"] = 0
                    entry["shadow_trades"] = 0
                    entry["recoveries"] = int(entry.get("recoveries", 0) or 0) + 1
                    return False, None, {
                        "recovered": True,
                        "shadow_confidence": round(confidence, 6),
                    }
                return True, str(reason), {
                    "shadow_confidence": round(confidence, 6),
                    "shadow_trades": entry.get("shadow_trades", 0),
                }
        return True, str(reason), {}
    if action == "wait":
        return True, "condition_policy_wait", {}
    return False, None, {}


def record_shadow_outcome(entry: Dict[str, Any], outcome: str) -> None:
    text = str(outcome or "").lower()
    if text not in ("win", "loss"):
        return
    if text == "win":
        entry["shadow_wins"] = int(entry.get("shadow_wins", 0) or 0) + 1
    else:
        entry["shadow_losses"] = int(entry.get("shadow_losses", 0) or 0) + 1
    entry["shadow_trades"] = int(entry.get("shadow_wins", 0) or 0) + int(
        entry.get("shadow_losses", 0) or 0
    )


def record_realized_outcome(
    entry: Dict[str, Any],
    outcome: str,
    profit: float,
    *,
    timestamp: float,
    policy: Mapping[str, Any],
) -> Optional[str]:
    """Update condition PnL/drawdown/streak; return a wait reason on breach."""
    text = str(outcome or "").lower()
    if text not in ("win", "loss", "draw"):
        return None
    entry["realized_trades"] = int(entry.get("realized_trades", 0) or 0) + 1
    if text == "win":
        entry["pnl"] = round(float(entry.get("pnl", 0.0) or 0.0) + float(profit), 6)
        entry["loss_streak"] = 0
    elif text == "loss":
        entry["pnl"] = round(float(entry.get("pnl", 0.0) or 0.0) + float(profit), 6)
        entry["loss_streak"] = int(entry.get("loss_streak", 0) or 0) + 1
    entry["peak"] = max(float(entry.get("peak", 0.0) or 0.0), float(entry["pnl"]))
    entry["drawdown"] = min(
        float(entry.get("drawdown", 0.0) or 0.0),
        float(entry["pnl"]) - float(entry["peak"]),
    )
    max_drawdown = _finite(policy.get("max_drawdown_usd"))
    if max_drawdown is not None and float(entry["drawdown"]) <= -max_drawdown + 1e-9:
        entry["waiting"] = True
        entry["waiting_reason"] = "condition_risk_drawdown"
        entry["waiting_since"] = float(timestamp)
        entry["shadow_wins"] = 0
        entry["shadow_losses"] = 0
        entry["shadow_trades"] = 0
        return "condition_risk_drawdown"
    max_streak = _finite(policy.get("max_losing_streak"))
    if (
        max_streak is not None
        and int(entry.get("loss_streak", 0) or 0) >= int(max_streak)
    ):
        entry["waiting"] = True
        entry["waiting_reason"] = "condition_risk_losing_streak"
        entry["waiting_since"] = float(timestamp)
        entry["shadow_wins"] = 0
        entry["shadow_losses"] = 0
        entry["shadow_trades"] = 0
        return "condition_risk_losing_streak"
    return None


def validate_trained_tier(raw: Any) -> Optional[str]:
    """Normalize an optional trained-tier name (conservative/balanced/aggressive)."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError("risk profile tier must be a string")
    tier = raw.strip().lower()
    if tier not in TRAINED_TIERS:
        raise ValueError(
            f"risk profile tier must be one of {TRAINED_TIERS}; got {raw!r}"
        )
    return tier


def validate_trained_admission(raw: Any) -> Dict[str, Any]:
    """Validate an optional trained-tier admission block."""
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError("risk profile admission must be an object")
    unknown = set(raw) - set(TRAINED_ADMISSION_KEYS)
    if unknown:
        raise ValueError(
            f"unknown risk profile admission keys: {sorted(unknown)}"
        )
    result: Dict[str, Any] = {}
    value = raw.get("min_probability")
    if value is not None:
        number = _finite(value)
        if number is None or not 0.0 <= number <= 1.0:
            raise ValueError("admission.min_probability must be 0..1")
        result["min_probability"] = float(number)
    value = raw.get("min_expected_value")
    if value is not None:
        number = _finite(value)
        if number is None or not -1.0 <= number <= 10.0:
            raise ValueError("admission.min_expected_value must be -1..10")
        result["min_expected_value"] = float(number)
    return result


def validate_trained_cooldown(raw: Any) -> Optional[float]:
    """Validate an optional profile-level signal cooldown override."""
    if raw is None:
        return None
    number = _finite(raw)
    if number is None or number < 0.0:
        raise ValueError("signal_cooldown_seconds must be finite and non-negative")
    return float(number)


def load_risk_profile(path: "Path | str") -> Dict[str, Any]:
    """Load and validate a pinned risk profile file (manual or trained)."""
    from pathlib import Path

    resolved = Path(path)
    payload = json.loads(resolved.read_text(encoding="utf-8"))
    if not isinstance(payload, Mapping):
        raise ValueError(f"risk profile must be a JSON object: {resolved}")
    # Accept either a wrapped risk profile or a bare condition_risk payload.
    if "condition_risk" in payload:
        raw_condition = payload.get("condition_risk")
    else:
        raw_condition = payload
    condition_risk = validate_condition_risk(raw_condition)
    tier = validate_trained_tier(payload.get("tier"))
    admission = (
        validate_trained_admission(payload.get("admission"))
        if "admission" in payload
        else {}
    )
    cooldown = validate_trained_cooldown(payload.get("signal_cooldown_seconds"))
    probability_bands = []
    band_derivation: Mapping[str, Any] = {}
    if "probability_bands" in payload:
        from engines.signal.event_driven.scorecard_v2 import (
            validate_v2_band_table,
        )

        probability_bands = validate_v2_band_table(
            payload.get("probability_bands") or ()
        )
        band_derivation = dict(payload.get("band_derivation") or {})
    result: Dict[str, Any] = {
        "path": str(resolved),
        "profile_id": str(payload.get("profile_id") or "risk-static"),
        "asset": payload.get("asset"),
        "condition_risk": condition_risk,
        "fit_metadata": dict(payload.get("fit_metadata") or {}),
    }
    if tier is not None:
        result["tier"] = tier
    if admission:
        result["admission"] = admission
    if cooldown is not None:
        result["signal_cooldown_seconds"] = float(cooldown)
    if probability_bands:
        result["probability_bands"] = probability_bands
        result["band_derivation"] = band_derivation
    return result


def cautious_policy_failures(
    policy: Mapping[str, Any],
    *,
    probability: Optional[float] = None,
    score: Optional[float] = None,
    expected_value: Optional[float] = None,
) -> List[str]:
    """Pure cautious-condition floor checks shared by runtime and simulation."""
    failures: List[str] = []
    min_score = _finite(policy.get("min_score"))
    if min_score is not None and (
        score is None or float(score) < float(min_score)
    ):
        failures.append("condition_cautious")
    min_probability = _finite(policy.get("min_probability"))
    if min_probability is not None and (
        probability is None or float(probability) < float(min_probability)
    ):
        failures.append("condition_cautious")
    min_expected = _finite(policy.get("min_expected_value"))
    if min_expected is not None and (
        expected_value is None or float(expected_value) < float(min_expected)
    ):
        failures.append("condition_cautious")
    return list(dict.fromkeys(failures))


class ConditionRiskController:
    """Shared static condition-risk controller for manual and trained signals."""

    def __init__(self, condition_risk: Optional[Mapping[str, Any]]) -> None:
        self.condition_risk: Dict[str, Any] = (
            validate_condition_risk(dict(condition_risk or {}))
            if condition_risk
            else {}
        )
        self.state: Dict[str, Any] = new_condition_state()
        self.shadow_pending: List[Dict[str, Any]] = []

    @property
    def enabled(self) -> bool:
        return bool(self.condition_risk)

    def roll(self, timestamp: float) -> None:
        if self.enabled:
            roll_condition_day(self.state, timestamp)

    def evaluate(
        self,
        source: Mapping[str, Any],
        *,
        probability: Optional[float] = None,
        expected_value: Optional[float] = None,
        score: Optional[float] = None,
    ) -> Dict[str, Any]:
        if not self.enabled:
            return {
                "key": "default",
                "facts": {},
                "action": "allow",
                "policy": {},
                "waiting": False,
                "wait_reason": None,
                "failures": [],
                "record": None,
            }
        resolved = resolve_condition(source, self.condition_risk)
        key = str(resolved.get("key") or "default")
        policy = (
            resolved.get("policy")
            if isinstance(resolved.get("policy"), Mapping)
            else {}
        )
        action = str(resolved.get("action") or "allow")
        entry = condition_entry(self.state, key)
        waiting, wait_reason, _ = condition_wait_status(
            entry, resolved, self.condition_risk
        )
        failures: List[str] = []
        if waiting:
            failures.append(str(wait_reason or "condition_wait"))
        elif action == "cautious":
            failures = cautious_policy_failures(
                policy,
                probability=probability,
                score=score,
                expected_value=expected_value,
            )
        record = condition_policy_view(resolved, entry, action)
        return {
            "key": key,
            "facts": dict(resolved.get("facts") or {}),
            "action": action,
            "policy": dict(policy),
            "waiting": bool(waiting),
            "wait_reason": wait_reason,
            "failures": failures,
            "record": record,
        }

    def schedule_shadow(
        self,
        *,
        key: str,
        event: Any,
        direction: int,
    ) -> None:
        if not self.enabled or int(direction) not in (-1, 1):
            return
        timestamp = float(getattr(event, "timestamp", 0.0) or 0.0)
        self.shadow_pending.append(
            {
                "expiry": timestamp + 60.0,
                "entry_price": float(getattr(event, "price", 0.0) or 0.0),
                "side": int(direction),
                "key": str(key or "default"),
                "event_id": int(getattr(event, "event_id", 0) or 0),
            }
        )
        if len(self.shadow_pending) > 500:
            self.shadow_pending = self.shadow_pending[-500:]

    def resolve_shadows(self, tick_time: float, price: float) -> List[str]:
        outcomes: List[str] = []
        remaining: List[Dict[str, Any]] = []
        for pending in self.shadow_pending:
            if float(pending.get("expiry", 0.0)) > tick_time:
                remaining.append(pending)
                continue
            entry_price = float(pending.get("entry_price", 0.0) or 0.0)
            side = int(pending.get("side", 0) or 0)
            if entry_price <= 0.0 or side not in (-1, 1):
                continue
            if abs(price - entry_price) <= 1e-12:
                outcome = "draw"
            else:
                win = (side > 0 and price > entry_price) or (
                    side < 0 and price < entry_price
                )
                outcome = "win" if win else "loss"
            entry = condition_entry(
                self.state, str(pending.get("key") or "default")
            )
            record_shadow_outcome(entry, outcome)
            outcomes.append(outcome)
        self.shadow_pending = remaining
        return outcomes

    def record_settlement(
        self,
        condition: Optional[Mapping[str, Any]],
        *,
        outcome: str,
        profit: float,
        timestamp: float,
    ) -> Optional[str]:
        if not self.enabled or not isinstance(condition, Mapping):
            return None
        key = str(condition.get("key") or "")
        text = str(outcome or "").lower()
        if not key or text not in ("win", "loss", "draw"):
            return None
        policy = (
            condition.get("policy")
            if isinstance(condition.get("policy"), Mapping)
            else {}
        )
        entry = condition_entry(self.state, key)
        return record_realized_outcome(
            entry,
            text,
            float(profit),
            timestamp=float(timestamp),
            policy=policy,
        )


def condition_policy_view(
    resolved: Mapping[str, Any],
    entry: Mapping[str, Any],
    learning_phase: str,
) -> Dict[str, Any]:
    """Compact JSON-safe condition record for signals and decision journals."""
    return {
        "key": resolved.get("key"),
        "facts": dict(_mapping(resolved.get("facts"))),
        "action": resolved.get("action"),
        "matched": bool(resolved.get("matched")),
        "policy": dict(_mapping(resolved.get("policy"))),
        "state": {
            "waiting": bool(entry.get("waiting")),
            "waiting_reason": entry.get("waiting_reason"),
            "waiting_since": entry.get("waiting_since"),
            "pnl": entry.get("pnl"),
            "drawdown": entry.get("drawdown"),
            "loss_streak": entry.get("loss_streak"),
            "shadow_wins": entry.get("shadow_wins"),
            "shadow_losses": entry.get("shadow_losses"),
            "shadow_trades": entry.get("shadow_trades"),
        },
        "learning_phase": learning_phase,
    }


__all__ = [
    "CONDITION_ACTIONS",
    "CONDITION_KEY_LEVELS",
    "CONDITION_RISK_SCHEMA_VERSION",
    "TRAINED_ADMISSION_KEYS",
    "TRAINED_TIERS",
    "ConditionRiskController",
    "condition_candidate_keys",
    "condition_entry",
    "condition_facts",
    "condition_policy_view",
    "condition_wait_status",
    "load_risk_profile",
    "new_condition_state",
    "record_realized_outcome",
    "record_shadow_outcome",
    "recovery_rules",
    "resolve_condition",
    "roll_condition_day",
    "shadow_posterior_confidence",
    "validate_condition_risk",
    "validate_trained_admission",
    "validate_trained_cooldown",
    "validate_trained_tier",
]
