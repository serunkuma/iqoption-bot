"""Cycle-driven signal engine.

Pipeline: streak -> seven-candle cycle -> C8 trigger T1/T2 -> features ->
decision -> Signal. The model is frozen; the engine never refits in session.
"""

from __future__ import annotations

from typing import Optional

from engines.contracts import RuntimeState, Signal, TickData
from engines.signal.quality import normalize_quality

from .c8_trigger import TriggerMeasurement, measure_all_triggers, pick_trigger
from .bar_trigger import measure_bar_trigger
from .calibration import CycleDrivenCalibration
from .cycle import SevenCandleCycle, measure_cycle
from .decision import CycleDecision, decide
from .features import CycleFeatureBuilder, CycleFeatureResult, TRIGGER_KIND_CODES
from .streak import Streak, detect_streak


class TriggerEngine:
    """Convert a streak and a seven-candle cycle into one direct Signal."""

    MODEL_NAME = "cycle_driven"
    SIGNAL_ROUTE = "direct"

    def __init__(self, settings, calibration=None) -> None:
        self.settings = settings
        if calibration is None:
            calibration = CycleDrivenCalibration.load()
        elif not isinstance(calibration, CycleDrivenCalibration):
            raise TypeError(
                "cycle_driven calibration must be a CycleDrivenCalibration"
            )
        self.calibration = calibration
        self.feature_builder = CycleFeatureBuilder()
        self.last_rejection: Optional[dict[str, str]] = None
        self._bar_last_open: Optional[float] = None
        self.model = None
        if calibration.mode == "trained":
            from .package_inference import CycleModel

            self.model = CycleModel(calibration.model_path)

    def update_from_context(self, tick: TickData, state: RuntimeState) -> None:
        """No-op. The model is frozen and manual."""
        return None

    def reset(self) -> None:
        self.last_rejection = None
        self._bar_last_open = None

    def generate_signal(
        self,
        *,
        tick: TickData,
        state: RuntimeState,
    ) -> Optional[Signal]:
        snapshot = state.data_feature_snapshot
        if snapshot is None:
            self.last_rejection = {
                "gate": "snapshot_unavailable",
                "reason": "No feature snapshot",
            }
            return None
        if not snapshot.readiness.snapshot_ready:
            self.last_rejection = {
                "gate": "candles_warming",
                "reason": snapshot.readiness.warmup_reason or "candles_warming",
            }
            return None

        source = snapshot.source
        context = snapshot.candle_context
        streak = detect_streak(
            source.completed_candles,
            context.atr_7,
            self.calibration.streak,
        )
        if streak is None:
            self.last_rejection = {
                "gate": "no_streak",
                "reason": "No 3+ candle streak",
            }
            return None
        cycle = measure_cycle(
            source.completed_candles,
            context.atr_7,
            self.calibration.cycle,
        )
        if cycle is None:
            self.last_rejection = {
                "gate": "no_cycle",
                "reason": "Seven-candle cycle unavailable",
            }
            return None

        if self.calibration.trigger_mode == "bar":
            open_timestamp = float(source.forming_open_timestamp)
            if self._bar_last_open == open_timestamp:
                self.last_rejection = {
                    "gate": "bar_evaluated",
                    "reason": "Forming candle already evaluated",
                }
                return None
            self._bar_last_open = open_timestamp
        trigger = self._measure_trigger(streak, cycle, source, context.atr_7)
        if trigger is None:
            self._emit_candidate(state, streak, None, None, None, "no_trigger")
            self.last_rejection = {
                "gate": "no_trigger",
                "reason": "No measured trigger fired",
            }
            return None

        features = self.feature_builder.build(
            source, context, streak, cycle, trigger
        )
        probability = (
            self.model.predict(features.features)
            if self.model is not None
            else None
        )
        payout = self._payout(state)
        decision = decide(
            streak,
            cycle,
            trigger,
            features,
            self.calibration,
            payout,
            probability=probability,
        )
        reason = (
            "admitted"
            if decision is not None
            else self._abstain_reason(trigger, payout, probability)
        )
        self._emit_candidate(state, streak, trigger, features, decision, reason)
        if decision is None:
            self.last_rejection = {
                "gate": "decision_abstain",
                "reason": reason,
            }
            return None

        self.last_rejection = None
        return self._build_signal(
            tick, state, source, streak, cycle, trigger, features, decision
        )

    def _measure_trigger(
        self,
        streak: Streak,
        cycle: SevenCandleCycle,
        source,
        atr: float,
    ) -> Optional[TriggerMeasurement]:
        if self.calibration.trigger_mode == "bar":
            open_timestamp = float(source.forming_open_timestamp)
            self._bar_last_open = open_timestamp
            return measure_bar_trigger(
                streak,
                cycle,
                open_timestamp=open_timestamp,
                open_price=float(source.forming_open_price),
                elapsed_seconds=max(
                    0.0, float(source.event_timestamp) - open_timestamp
                ),
            )
        return pick_trigger(
            measure_all_triggers(
                streak,
                open_timestamp=source.forming_open_timestamp,
                open_price=source.forming_open_price,
                ticks=source.forming_ticks,
                event_timestamp=source.event_timestamp,
                atr=atr,
                config=self.calibration.trigger,
            )
        )

    def _payout(self, state: RuntimeState) -> Optional[float]:
        for name in ("payout_rate", "payout", "current_payout"):
            value = getattr(state, name, None)
            if value is not None:
                return float(value)
        return None

    def _abstain_reason(
        self,
        trigger: TriggerMeasurement,
        payout: Optional[float],
        probability: Optional[float],
    ) -> str:
        if payout is not None and payout < self.calibration.payout_floor:
            return "payout_below_floor"
        effective_probability = (
            probability
            if probability is not None
            else float(self.calibration.rule_probability)
        )
        if effective_probability < self.calibration.min_probability:
            return "below_probability_gate"
        if self.calibration.mode == "rule":
            return "cycle_phase"
        return "decision_abstain"

    def _emit_candidate(
        self,
        state: RuntimeState,
        streak: Streak,
        trigger: Optional[TriggerMeasurement],
        features: Optional[CycleFeatureResult],
        decision: Optional[CycleDecision],
        reason: str,
    ) -> None:
        sink = getattr(state, "candidate_sink", None)
        if sink is None:
            return
        try:
            direction = None
            trade_type = "none"
            probability = None
            score = None
            if decision is not None:
                direction = "CALL" if decision.direction > 0 else "PUT"
                trade_type = decision.trade_type
                probability = float(decision.probability)
                score = float(decision.probability)
            elif trigger is not None:
                trade_type = (
                    "continuation" if trigger.state == "accept" else "mean_reversion"
                )
            feature_map = dict(features.features) if features is not None else {}
            levels = dict(features.levels) if features is not None else {}
            tick = getattr(state, "current_tick", None)
            fallback_price = float(getattr(tick, "current_price", 0.0) or 0.0)
            entry_price = (
                float(trigger.entry_price)
                if trigger is not None and trigger.entry_price > 0
                else fallback_price
            )
            timestamp = (
                float(features.timestamp)
                if features is not None
                else float(getattr(tick, "timestamp_ms", 0) or 0) / 1000.0
            )
            sink(
                timestamp=timestamp,
                asset=state.asset,
                entry_price=entry_price,
                pip_size=0.0,
                event_id=(
                    int(TRIGGER_KIND_CODES.get(trigger.trigger_kind, 0))
                    if trigger is not None
                    else 0
                ),
                event_direction=(
                    int(trigger.direction)
                    if trigger is not None
                    else int(streak.direction)
                ),
                reading=trade_type,
                direction=direction,
                score=score,
                probability=probability,
                calibrated=decision is not None,
                level=1,
                min_score=float(self.calibration.min_probability),
                admitted=decision is not None,
                reason=reason,
                features=feature_map,
                available_features=sorted(feature_map),
                levels=levels,
                chain=None,
            )
        except Exception:
            # Ledger failures must never affect trading.
            pass

    def _build_signal(
        self,
        tick: TickData,
        state: RuntimeState,
        source,
        streak: Streak,
        cycle: SevenCandleCycle,
        trigger: TriggerMeasurement,
        features: CycleFeatureResult,
        decision: CycleDecision,
    ) -> Signal:
        direction = "CALL" if decision.direction > 0 else "PUT"
        probability = float(decision.probability)
        quality = normalize_quality(probability, calibrated=False, probability=None)
        entry_price = float(
            getattr(tick, "current_price", 0.0) or source.current_price
        )
        timestamp = float(source.event_timestamp)
        valid = int(self.calibration.signal_valid_for_seconds)
        context = {
            "asset": state.asset,
            "entry_price": entry_price,
            "duration_seconds": int(self.calibration.expiry_seconds),
            "position_type": decision.trade_type,
            "trade_type": decision.trade_type,
            "setup_type": f"{direction}_{decision.trade_type.upper()}",
            "streak_length": int(streak.length),
            "streak_direction": int(streak.direction),
            "cycle_position": float(cycle.position),
            "cycle_shape": cycle.shape,
            "cycle_amplitude_atr": float(cycle.amplitude_atr),
            "trigger_state": trigger.state,
            "trigger_kind": trigger.trigger_kind,
            "trigger_probe": bool(trigger.t1_probe),
            "trigger_failed": bool(trigger.t2_failed),
            "probe_distance_atr": float(trigger.probe_distance_atr),
            "trigger_body_atr": float(trigger.body_atr),
            "trigger_velocity_atr": float(trigger.velocity_atr),
            "trigger_acceleration_atr": float(trigger.acceleration_atr),
            "trigger_elapsed_seconds": float(trigger.elapsed_seconds),
            "features": dict(features.features),
            "levels": dict(features.levels),
            "payout_floor": float(self.calibration.payout_floor),
            "mode": self.calibration.mode,
            "signal_valid_for_seconds": valid,
            "signal_expires_at": timestamp + valid,
        }
        return Signal(
            direction=direction,
            asset=state.asset,
            entry_price=entry_price,
            duration_seconds=int(self.calibration.expiry_seconds),
            confidence=quality.confidence,
            probability=quality.probability,
            risk_score=quality.risk_score,
            risk_adjusted_edge=quality.risk_adjusted_edge,
            setup_type=f"{direction}_{decision.trade_type.upper()}",
            trigger_context=(
                f"streak_{streak.length}_cycle_{cycle.shape}_{trigger.state}"
            ),
            reasons=[
                "cycle_driven",
                f"streak={streak.length}",
                f"cycle_position={cycle.position:.2f}",
                f"trigger={trigger.state}",
            ],
            invalidations=[],
            timestamp=timestamp,
            context_snapshot=context,
            signal_valid_for_seconds=valid,
            signal_expires_at=timestamp + valid,
            trade_type=decision.trade_type,
            confidence_is_calibrated_probability=False,
        )


__all__ = ["TriggerEngine"]
