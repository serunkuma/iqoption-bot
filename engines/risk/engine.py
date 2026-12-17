"""Risk engine between the signal engine and execution.

Owns the stake mode (fixed / martingale / dynamic), applies explicit caps, and
returns an explainable RiskDecision. Fixed and martingale behavior delegates to
the existing stake policies. Dynamic stake is driven by the matcher decision:
probability band cap times conviction, with the configured base stake as the
hard minimum. Settings are snapshotted at construction; nothing changes mid-run.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional

from engines.risk.stake import (
    DynamicStakePolicy,
    MartingaleStateStore,
    build_stake_policy,
)


def _round_down(value: float, step: float) -> float:
    if step <= 0:
        return float(value)
    units = math.floor((float(value) / float(step)) + 1e-9)
    return round(float(units) * float(step), 6)


@dataclass(frozen=True)
class RiskDecision:
    allowed: bool
    reason: str
    stake_mode: str
    base_stake: float
    stake: float
    multiplier: float
    level: int
    probability_used: Optional[float] = None
    probability_source: Optional[str] = None
    probability_band: Optional[str] = None
    band_cap: Optional[float] = None
    conviction: Optional[float] = None
    weighted_score: Optional[float] = None
    components: Mapping[str, Any] = field(default_factory=dict)
    cap_applied: Optional[str] = None
    policy_hash: str = ""
    details: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": "1.0.0",
            "allowed": bool(self.allowed),
            "reason": self.reason,
            "stake_mode": self.stake_mode,
            "base_stake": float(self.base_stake),
            "stake": float(self.stake),
            "multiplier": float(self.multiplier),
            "level": int(self.level),
            "probability_used": self.probability_used,
            "probability_source": self.probability_source,
            "probability_band": self.probability_band,
            "band_cap": self.band_cap,
            "conviction": self.conviction,
            "weighted_score": self.weighted_score,
            "components": dict(self.components),
            "cap_applied": self.cap_applied,
            "policy_hash": self.policy_hash,
            "details": dict(self.details),
        }


class RiskEngine:
    """Shared sizing gate for manual and trained signals."""

    def __init__(
        self,
        settings: Any,
        *,
        asset: Optional[str] = None,
        store: Optional[MartingaleStateStore] = None,
        stake_policy: Optional[Any] = None,
    ) -> None:
        self.settings = settings
        self.asset = asset or getattr(getattr(settings, "asset", None), "symbol", "") or ""
        self.stake_mode = str(getattr(settings.execution, "stake_mode", "fixed"))
        self.base_stake = float(settings.execution.stake)
        self._dynamic_enabled = bool(
            getattr(getattr(settings.execution, "dynamic_stake", None), "enabled", False)
        )
        self._martingale_enabled = bool(
            getattr(getattr(settings.execution, "martingale", None), "enabled", False)
        )
        self._stake_policy = (
            stake_policy
            if stake_policy is not None
            else build_stake_policy(settings, asset=self.asset, store=store)
        )
        self.policy_hash = self._snapshot_hash(settings)
        self._last_condition_action: Optional[str] = None

    @staticmethod
    def _condition_from_signal(signal: Any) -> Dict[str, Any]:
        context = getattr(signal, "context_snapshot", None)
        if not isinstance(context, Mapping):
            context = signal if isinstance(signal, Mapping) else {}
        condition = context.get("condition") if isinstance(context, Mapping) else None
        return dict(condition) if isinstance(condition, Mapping) else {}

    @staticmethod
    def _snapshot_hash(settings: Any) -> str:
        try:
            payload = (
                settings.to_dict()
                if callable(getattr(settings, "to_dict", None))
                else {}
            )
            execution = payload.get("execution") if isinstance(payload, dict) else None
            stable = {
                "mode": payload.get("mode") if isinstance(payload, dict) else None,
                "execution": execution,
                "asset": payload.get("asset") if isinstance(payload, dict) else None,
            }
            # Include the original settings and lane calibration bytes.
            if callable(getattr(settings, "settings_hash", None)):
                stable["settings_hash"] = settings.settings_hash()
        except Exception:
            stable = {
                "stake": getattr(getattr(settings, "execution", None), "stake", None),
                "stake_mode": str(
                    getattr(getattr(settings, "execution", None), "stake_mode", "fixed")
                ),
            }
        encoded = json.dumps(stable, sort_keys=True, default=str).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    # -- stake policy compatible surface ---------------------------------
    @property
    def stake_policy(self) -> Any:
        return self._stake_policy

    @property
    def current_level(self) -> int:
        return int(getattr(self._stake_policy, "current_level", 1) or 1)

    @property
    def max_level(self) -> int:
        return int(getattr(self._stake_policy, "max_level", 1) or 1)

    @property
    def consecutive_losses(self) -> int:
        return int(getattr(self._stake_policy, "consecutive_losses", 0) or 0)

    @property
    def busts(self) -> int:
        return int(getattr(self._stake_policy, "busts", 0) or 0)

    @property
    def last_outcome(self) -> Optional[str]:
        return getattr(self._stake_policy, "last_outcome", None)

    @property
    def halt_scope(self) -> str:
        return str(getattr(self._stake_policy, "halt_scope", "lane"))

    @property
    def halted(self) -> bool:
        return bool(getattr(self._stake_policy, "halted", False))

    @property
    def halt_reason(self) -> Optional[str]:
        return getattr(self._stake_policy, "halt_reason", None)

    @property
    def full_bust_exposure(self) -> float:
        return float(
            getattr(self._stake_policy, "full_bust_exposure", self.base_stake)
        )

    def current_amount(self) -> float:
        return float(self._stake_policy.current_amount())

    def amount(self) -> float:
        return self.current_amount()

    def on_settlement(self, outcome: Any) -> str:
        if self._last_condition_action == "cautious":
            # Cautious conditions are fixed-only: never advance a ladder.
            self._last_condition_action = None
            return "condition_cautious_hold"
        self._last_condition_action = None
        return str(self._stake_policy.on_settlement(outcome))

    def reset(self) -> None:
        reset = getattr(self._stake_policy, "reset", None)
        if callable(reset):
            reset()

    def apply_shared_state(self, state: Optional[Mapping[str, Any]]) -> None:
        """Adopt ladder state owned by the daemon account coordinator."""

        if not isinstance(state, Mapping):
            return
        policy = self._stake_policy
        # Only the persistent martingale policy keeps mutable ladder fields;
        # fixed and dynamic policies stay at their static base level.
        if not hasattr(policy, "state_key"):
            return
        if "level" in state:
            try:
                level = int(state.get("level") or 1)
            except (TypeError, ValueError):
                level = 1
            if 1 <= level <= int(getattr(policy, "max_level", level) or level):
                policy.level = level
        if "consecutive_losses" in state:
            try:
                policy.consecutive_losses = max(0, int(state.get("consecutive_losses") or 0))
            except (TypeError, ValueError):
                pass
        if "busts" in state:
            try:
                policy.busts = max(0, int(state.get("busts") or 0))
            except (TypeError, ValueError):
                pass
        if "last_outcome" in state:
            policy.last_outcome = state.get("last_outcome")
        if "recovered_streaks" in state:
            try:
                policy.recovered_streaks = max(0, int(state.get("recovered_streaks") or 0))
            except (TypeError, ValueError):
                pass
        if "halted" in state:
            policy.halted = bool(state.get("halted"))
        if "halt_reason" in state:
            policy.halt_reason = state.get("halt_reason")
        if state.get("halt_scope") in ("lane", "account"):
            policy.halt_scope = str(state.get("halt_scope"))

    def snapshot(self) -> Dict[str, Any]:
        payload = dict(self._stake_policy.snapshot())
        payload["stake_mode"] = self.stake_mode
        payload["risk_policy_hash"] = self.policy_hash
        payload["base_stake"] = self.base_stake
        return payload

    # -- decision --------------------------------------------------------
    def evaluate(
        self,
        signal: Any,
        *,
        playbook_decision: Optional[Mapping[str, Any]] = None,
        balance: Optional[float] = None,
        payout: Optional[float] = None,
        broker_max_stake: Optional[float] = None,
    ) -> RiskDecision:
        condition = self._condition_from_signal(signal)
        condition_action = str(condition.get("action") or "allow").strip().lower()
        if condition_action == "wait":
            self._last_condition_action = "wait"
            return RiskDecision(
                allowed=False,
                reason="condition_wait",
                stake_mode=self.stake_mode,
                base_stake=self.base_stake,
                stake=0.0,
                multiplier=0.0,
                level=1,
                policy_hash=self.policy_hash,
                cap_applied="condition_wait",
                details={"condition": condition, "policy": self.snapshot()},
            )
        if condition_action == "cautious":
            self._last_condition_action = "cautious"
            return RiskDecision(
                allowed=True,
                reason="condition_cautious_fixed",
                stake_mode="fixed",
                base_stake=self.base_stake,
                stake=self.base_stake,
                multiplier=1.0,
                level=1,
                policy_hash=self.policy_hash,
                cap_applied="condition_cautious_fixed",
                details={
                    "condition": condition,
                    "policy": self.snapshot(),
                    "note": "cautious condition forces base stake and disables ladder/dynamic amplification",
                },
            )
        self._last_condition_action = "allow"
        if self._dynamic_enabled:
            return self._evaluate_dynamic(
                signal,
                playbook_decision=playbook_decision,
                balance=balance,
                payout=payout,
                broker_max_stake=broker_max_stake,
            )
        stake = float(self._stake_policy.current_amount())
        level = int(getattr(self._stake_policy, "current_level", 1) or 1)
        if self._martingale_enabled:
            reason = f"martingale_level_{level}"
        else:
            reason = "fixed"
        return RiskDecision(
            allowed=True,
            reason=reason,
            stake_mode=self.stake_mode,
            base_stake=self.base_stake,
            stake=stake,
            multiplier=(
                1.0 if self.base_stake <= 0 else round(stake / self.base_stake, 6)
            ),
            level=level,
            policy_hash=self.policy_hash,
            details={
                "policy": self.snapshot(),
                "playbook_decision": (
                    None
                    if playbook_decision is None
                    else {
                        "playbook_id": playbook_decision.get("playbook_id"),
                        "status": playbook_decision.get("status"),
                        "decision": playbook_decision.get("decision"),
                        "policy": playbook_decision.get("policy"),
                    }
                ),
            },
        )

    def _evaluate_dynamic(
        self,
        signal: Any,
        *,
        playbook_decision: Optional[Mapping[str, Any]],
        balance: Optional[float],
        payout: Optional[float],
        broker_max_stake: Optional[float],
    ) -> RiskDecision:
        dynamic = self.settings.execution.dynamic_stake
        base = self.base_stake
        decision = dict(playbook_decision or {})
        sizing = dict(decision.get("sizing") or {})
        eligible = bool(decision.get("eligible")) and decision.get("decision") == "pass"
        status = decision.get("status")
        sizing_probability = sizing.get("probability_used")
        if sizing_probability is None:
            sizing_probability = decision.get("probability_estimate")
        probability = (
            float(sizing_probability)
            if isinstance(sizing_probability, (int, float))
            and not isinstance(sizing_probability, bool)
            else None
        )
        probability_source = sizing.get("probability_source") or decision.get(
            "probability_source"
        )
        band = sizing.get("band_id")
        band_cap = float(sizing.get("band_cap", 1.0) or 1.0)
        conviction = float(sizing.get("conviction", 0.0) or 0.0)
        if not eligible:
            band_cap = 1.0
            conviction = 0.0
            reason = (
                "dynamic_base_only_no_decision"
                if playbook_decision is None
                else f"dynamic_base_only_{decision.get('decision') or 'unqualified'}"
            )
        else:
            reason = "dynamic_pass"
        caps: Dict[str, float] = {"base": base}
        max_multiplier = float(dynamic.max_multiplier)
        cap_multiplier = max(1.0, min(max_multiplier, band_cap))
        cap = base * cap_multiplier
        cap_applied: Optional[str] = None
        if dynamic.max_stake is not None and float(dynamic.max_stake) < cap - 1e-9:
            cap = float(dynamic.max_stake)
            cap_applied = "max_stake"
        if balance is not None and float(balance) <= 0:
            return RiskDecision(
                allowed=False,
                reason="balance_unavailable",
                stake_mode="dynamic",
                base_stake=base,
                stake=0.0,
                multiplier=1.0,
                level=1,
                probability_used=probability,
                probability_source=probability_source,
                probability_band=band,
                band_cap=cap_multiplier,
                conviction=round(conviction, 6),
                weighted_score=sizing.get("weighted_axis_score"),
                components=dict(sizing.get("components") or {}),
                cap_applied="balance_unavailable",
                policy_hash=self.policy_hash,
                details={"policy": self.snapshot()},
            )
        if balance is not None and float(balance) + 1e-9 < base:
            return RiskDecision(
                allowed=False,
                reason="balance_below_base_stake",
                stake_mode="dynamic",
                base_stake=base,
                stake=0.0,
                multiplier=1.0,
                level=1,
                probability_used=probability,
                probability_source=probability_source,
                probability_band=band,
                band_cap=cap_multiplier,
                conviction=round(conviction, 6),
                weighted_score=sizing.get("weighted_axis_score"),
                components=dict(sizing.get("components") or {}),
                cap_applied="balance_below_base_stake",
                policy_hash=self.policy_hash,
                details={"policy": self.snapshot()},
            )
        if balance is not None and float(dynamic.max_stake_pct_balance) > 0:
            balance_cap = float(balance) * float(dynamic.max_stake_pct_balance)
            # Base stake is the configured minimum; never shrink below it.
            balance_cap = max(base, balance_cap)
            if balance_cap < cap - 1e-9:
                cap = balance_cap
                cap_applied = "max_stake_pct_balance"
        if balance is not None and float(balance) < cap - 1e-9:
            # Never let conviction sizing exceed the available balance.
            cap = float(balance)
            cap_applied = "balance"
        if broker_max_stake is not None and float(broker_max_stake) < cap - 1e-9:
            cap = float(broker_max_stake)
            cap_applied = "broker_max_stake"
        caps["effective_cap"] = round(cap, 6)
        if cap + 1e-9 < base:
            return RiskDecision(
                allowed=False,
                reason="cap_below_base_stake",
                stake_mode="dynamic",
                base_stake=base,
                stake=0.0,
                multiplier=1.0,
                level=1,
                probability_used=probability,
                probability_source=probability_source,
                probability_band=band,
                band_cap=cap_multiplier,
                conviction=round(conviction, 6),
                weighted_score=sizing.get("weighted_axis_score"),
                components=dict(sizing.get("components") or {}),
                cap_applied=cap_applied or "cap_below_base_stake",
                policy_hash=self.policy_hash,
                details={"policy": self.snapshot(), "caps": caps},
            )
        raw_stake = base * (1.0 + (cap_multiplier - 1.0) * conviction)
        raw_stake = min(raw_stake, cap)
        step = float(dynamic.stake_step)
        stake = _round_down(raw_stake, step)
        if stake < base:
            stake = base
        if stake > cap + 1e-9:
            stake = _round_down(cap, step)
            if stake < base:
                stake = base
        multiplier = round(stake / base, 6) if base > 0 else 1.0
        return RiskDecision(
            allowed=True,
            reason=reason,
            stake_mode="dynamic",
            base_stake=base,
            stake=float(stake),
            multiplier=float(multiplier),
            level=1,
            probability_used=probability,
            probability_source=probability_source,
            probability_band=band,
            band_cap=cap_multiplier,
            conviction=round(conviction, 6),
            weighted_score=sizing.get("weighted_axis_score"),
            components=dict(sizing.get("components") or {}),
            cap_applied=cap_applied,
            policy_hash=self.policy_hash,
            details={
                "policy": self.snapshot(),
                "caps": caps,
                "payout": payout,
                "status": status,
                "playbook_id": decision.get("playbook_id"),
                "playbook_policy": decision.get("policy"),
                "sizing": sizing,
            },
        )


__all__ = ["RiskDecision", "RiskEngine"]
