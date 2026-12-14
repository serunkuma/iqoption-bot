"""Selectable direct-signal model for C5-C8 auction events."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from engines.contracts import RuntimeState, Signal, TickData

from .calibration import EventDrivenCalibration
from .contract import EVENT_EXPIRY_SECONDS, TRAINED_PACKAGE_SCHEMA_VERSION
from .decision import (
    CandidateEvaluation,
    EventDecision,
    WeightedDecisionEngine,
)
from .event_detector import EventDetector
from .feature_schema import EVENT_TYPES, READINGS_BY_EVENT
from .filter_features import FilterFeatureBuilder
from .package_inference import TrainedPackageEngine
from .trade_classification import candidate_direction
from .cadence import CadenceGuard
from .chain import EventChainMemory, context_tags
from .chain_runtime import (
    ChainPolicy,
    ChainSettings,
    ChainStore,
    ForwardLabeler,
    MotifMemory,
    PendingLabel,
    load_seed,
)
from .features import EventFeatureBuilder, InsufficientFeatureData
from engines.signal.quality import normalize_quality

if TYPE_CHECKING:
    from engines.data.feature_builder import MarketSnapshot


@dataclass
class _ChainState:
    settings: ChainSettings
    events: EventChainMemory
    store: ChainStore
    labeler: ForwardLabeler
    policy: ChainPolicy


class TriggerEngine:
    """Convert auction events into one deterministic direct Signal."""

    MODEL_NAME = "event_driven"
    SIGNAL_ROUTE = "direct"

    def __init__(
        self,
        settings: Any,
        calibration: Optional[Any] = None,
    ) -> None:
        self.settings = settings
        if calibration is None:
            calibration = EventDrivenCalibration.load()
        elif not isinstance(calibration, EventDrivenCalibration):
            raise TypeError("event_driven calibration must be an EventDrivenCalibration")
        self.calibration = calibration
        self.detector = EventDetector(calibration.detector)
        self.feature_builder = EventFeatureBuilder()
        self._chain_settings = calibration.chain
        self._chain_states: Dict[tuple[str, str], _ChainState] = {}
        self.decision_engine: Optional[WeightedDecisionEngine] = None
        if calibration.mode == "manual":
            self.decision_engine = WeightedDecisionEngine(
                settings=calibration.decision,
                caps=calibration.evidence_caps,
                weights=calibration.weights,
                curve=calibration.calibration,
                expiry_seconds=calibration.expiry_seconds,
            )
        self._trained_engine: Optional[Any] = None
        self._trained_asset: Optional[str] = None
        self._package_engine: Optional[TrainedPackageEngine] = None
        self._manifest_scope: Optional[str] = None
        self._manifest_path: Optional[str] = None
        self._filter_builder = FilterFeatureBuilder()
        self._cadence = CadenceGuard(last_trade_at=None)
        self.last_rejection: Optional[dict[str, str]] = None
        self._live_override_warned = False

    def update_from_context(self, tick: TickData, state: RuntimeState) -> None:
        """No-op. Model updates are manual and offline; the runtime never refits."""
        return None

    def generate_signal(
        self,
        *,
        tick: TickData,
        state: RuntimeState,
    ) -> Optional[Signal]:
        source = self._chain_source(state)
        chain_state = self._ensure_chain(state.asset, source)
        self._resolve_chain_labels(state.asset, source, tick)

        snapshot: Optional["MarketSnapshot"] = state.data_feature_snapshot
        if snapshot is None:
            self.last_rejection = {
                "gate": "feature_snapshot_unavailable",
                "reason": "Candle history is not ready",
            }
            return None
        if not snapshot.readiness.snapshot_ready:
            self.last_rejection = {
                "gate": "candles_warming",
                "reason": snapshot.readiness.warmup_reason or "candles_warming",
            }
            return None

        try:
            result = self.feature_builder.build(
                snapshot.source,
                context=snapshot.candle_context,
                hour=snapshot.hour_auction,
            )
        except (ValueError, InsufficientFeatureData) as exc:
            self.last_rejection = {
                "gate": "three_candle_profile_warming",
                "reason": str(exc),
            }
            return None

        events = self.detector.detect(state.asset, snapshot.source, result)
        if not events:
            self.last_rejection = {"gate": "no_event", "reason": "No auction event fired"}
            return None
        events = self._attach_chain(state.asset, source, events)
        for event in events:
            self._bump(state, f"matched:{event.event_id}")
        self._bump(state, "matched", len(events))

        if self.calibration.mode == "trained":
            signal = self._generate_trained_signal(events, snapshot, state)
        else:
            signal = self._generate_manual_signal(events, snapshot, state)
        return signal

    def _attach_chain(self, asset: str, source: str, events: list) -> list:
        """Attach the prior auction story, then remember this tick's events.

        Events that fire on the same tick are not chained to each other: they
        describe one moment, not a sequence.
        """
        chain_state = self._chain_states[(asset, source)]
        enriched = []
        for event in events:
            tags = context_tags(event.features)
            chain = chain_state.events.features(
                asset=asset,
                event_id=event.event_id,
                direction=event.event_direction,
                timestamp=event.timestamp,
                tags=tags,
            )
            enriched.append(replace(event, chain=chain))
        for event in enriched:
            chain_state.events.observe_event(
                asset=asset,
                event_id=event.event_id,
                direction=event.event_direction,
                timestamp=event.timestamp,
                tags=context_tags(event.features),
            )
        return enriched

    @staticmethod
    def _chain_source(state: RuntimeState) -> str:
        source = str(getattr(state, "run_source", "live") or "live")
        run_id = str(getattr(state, "run_id", "") or "")
        if source == "backtest" and run_id:
            return f"backtest/{run_id}"
        return source

    def _ensure_chain(self, asset: str, source: str) -> _ChainState:
        key = (asset, source)
        state = self._chain_states.get(key)
        if state is None:
            store, motifs, _ = load_seed(self._chain_settings, asset, source)
            state = _ChainState(
                settings=self._chain_settings,
                events=EventChainMemory(),
                store=store,
                labeler=ForwardLabeler(),
                policy=ChainPolicy(self._chain_settings, motifs),
            )
            self._chain_states[key] = state
        if self.decision_engine is not None:
            self.decision_engine.chain_policy = state.policy
        return state

    def _resolve_chain_labels(
        self, asset: str, source: str, tick: TickData
    ) -> None:
        state = self._chain_states.get((asset, source))
        if state is None:
            return
        timestamp = float(getattr(tick, "timestamp_ms", 0) or 0) / 1000.0
        if timestamp <= 0:
            return
        price = float(getattr(tick, "current_price", 0.0) or 0.0)
        for row in state.labeler.resolve(timestamp, price):
            if row.get("win") is not None:
                state.policy.memory.add_chain(
                    row,
                    bool(row["win"]),
                    asset=asset,
                    timestamp=float(row["timestamp"]),
                    seed=False,
                )
            if state.settings.memory_append:
                state.store.append(asset, row)

    def _register_chain_labels(
        self,
        asset: str,
        events: list,
        evaluations: Optional[list] = None,
        state: Optional[RuntimeState] = None,
        source: str = "live",
    ) -> None:
        chain_state = self._chain_states.get((asset, source))
        if chain_state is None:
            return
        best: Dict[int, Any] = {}
        for evaluation in evaluations or ():
            if evaluation.direction == 0 or evaluation.score is None:
                continue
            current = best.get(evaluation.event.event_id)
            if current is None or evaluation.score > current.score:
                best[evaluation.event.event_id] = evaluation
        run_id = getattr(state, "run_id", None)
        for event in events:
            evaluation = best.get(event.event_id)
            direction = (
                int(evaluation.direction)
                if evaluation is not None
                else int(event.event_direction)
            )
            chain_state.labeler.register(
                PendingLabel(
                    asset=asset,
                    run_id=run_id,
                    timestamp=float(event.timestamp),
                    expiry_seconds=int(chain_state.settings.label_expiry_seconds),
                    entry_price=float(event.price),
                    direction=direction,
                    chain=dict(event.chain),
                    event_id=int(event.event_id),
                    event_direction=int(event.event_direction),
                    tags=str(event.chain.get("tags") or ""),
                )
            )

    def flush_chain(self, timestamp: float) -> None:
        for (asset, _source), chain_state in self._chain_states.items():
            for row in chain_state.labeler.flush(float(timestamp)):
                if chain_state.settings.memory_append:
                    chain_state.store.append(asset, row)

    def _load_trained_engine(self, asset: str) -> Any:
        if self._trained_engine is not None and self._trained_asset == asset:
            return self._trained_engine
        if not self.calibration.trained_manifest:
            raise ValueError("trained_manifest is not configured")
        manifest_path = Path(self.calibration.trained_manifest)
        with manifest_path.open("r", encoding="utf-8") as source:
            manifest = json.load(source)
        if not isinstance(manifest, dict):
            raise ValueError("trained manifest must be a JSON object")
        self._manifest_scope = manifest.get("promotion_scope")
        self._manifest_path = str(manifest_path)
        if manifest.get("asset") != asset:
            raise ValueError(
                f"trained manifest asset {manifest.get('asset')!r} does not match {asset!r}"
            )
        artifact_path = manifest.get("artifact_path")
        if not isinstance(artifact_path, str) or not artifact_path:
            raise ValueError("trained manifest has no artifact_path")
        package_dir = Path(artifact_path)
        metadata_path = package_dir / "metadata.json"
        with metadata_path.open("r", encoding="utf-8") as source:
            artifact_metadata = json.load(source)
        if artifact_metadata.get("artifact_schema_version") == TRAINED_PACKAGE_SCHEMA_VERSION:
            self._package_engine = TrainedPackageEngine(package_dir, asset)
            self._trained_engine = self._package_engine
            self._trained_asset = asset
            return self._package_engine
        from .inference import TrainedSignalEngine

        self._trained_engine = TrainedSignalEngine(package_dir, asset)
        self._trained_asset = asset
        return self._trained_engine

    def _generate_trained_signal(
        self,
        events: list,
        snapshot: "MarketSnapshot",
        state: RuntimeState,
    ) -> Optional[Signal]:
        try:
            engine = self._load_trained_engine(state.asset)
        except (OSError, ValueError, RuntimeError) as exc:
            self.last_rejection = {
                "gate": "trained_artifact_unavailable",
                "reason": str(exc),
            }
            return None

        if self.decision_engine is None:
            self.decision_engine = WeightedDecisionEngine(
                settings=self.calibration.decision,
                caps=self.calibration.evidence_caps,
                weights={},
                curve=self.calibration.calibration,
                expiry_seconds=self.calibration.expiry_seconds,
            )
        if isinstance(engine, TrainedPackageEngine):
            return self._generate_package_signal(events, snapshot, state)
        self._register_chain_labels(
            state.asset, events, None, state, self._chain_source(state)
        )

        best: Optional[tuple] = None
        level = _martingale_level(state)
        floor = self.decision_engine.settings.min_score_for(level)
        for event in events:
            try:
                forecasts = engine.forecast(event)
            except (OSError, ValueError, RuntimeError) as exc:
                self.last_rejection = {
                    "gate": "trained_artifact_unavailable",
                    "reason": str(exc),
                }
                return None
            for forecast in forecasts:
                if forecast.direction == "ABSTAIN":
                    continue
                if abs(float(forecast.predicted_delta_pips)) < float(
                    self.calibration.min_delta_pips
                ):
                    continue
                if float(forecast.calibrated_probability) < floor:
                    self._bump(state, "abstain:below_min_score")
                    continue
                direction = 1 if forecast.direction == "CALL" else -1
                reading = self.decision_engine.reading_for_direction(event, direction)
                if reading not in READINGS_BY_EVENT[event.event_id]:
                    continue
                rejection = self.decision_engine.structural_reject(
                    event, reading, direction
                )
                if rejection is not None:
                    self._bump(state, f"abstain:{rejection}")
                    continue
                key = (
                    abs(float(forecast.predicted_delta_pips)),
                    -int(forecast.expiry_seconds),
                )
                if best is None or key > best[0]:
                    best = (key, event, forecast, reading)

        if best is None:
            self.last_rejection = {
                "gate": "trained_no_decision",
                "reason": "No forecast passed min_delta_pips and the structural rules",
            }
            return None

        _, event, forecast, reading = best
        direction_label = str(forecast.direction)
        self._bump(state, f"selected:{event.event_id}")
        self._bump(state, "selected")
        self.last_rejection = None
        signal = self._build_signal(
            event=event,
            reading=reading,
            direction=direction_label,
            confidence=float(forecast.calibrated_probability),
            calibrated=True,
            probability=float(forecast.calibrated_probability),
            expiry=int(forecast.expiry_seconds),
            snapshot=snapshot,
            mode="trained",
            decision_details={
                "predicted_delta_pips": float(forecast.predicted_delta_pips),
                "trained_artifact_version": getattr(self._trained_engine, "version", None),
                "min_score": floor,
                "martingale_level": level,
            },
        )
        return signal

    def _generate_manual_signal(
        self,
        events: list,
        snapshot: "MarketSnapshot",
        state: RuntimeState,
    ) -> Optional[Signal]:
        if self.decision_engine is None:
            self.last_rejection = {
                "gate": "manual_calibration_missing",
                "reason": "Manual mode requires calibrated weights",
            }
            return None

        level = _martingale_level(state)
        evaluations = self.decision_engine.evaluate_all(tuple(events), level=level)
        self._emit_candidates(state, evaluations)
        self._register_chain_labels(
            state.asset, events, evaluations, state, self._chain_source(state)
        )
        for evaluation in evaluations:
            if not evaluation.admitted:
                self._bump(state, f"abstain:{evaluation.reason}")
        candidates_by_event = {
            evaluation.event.event_id
            for evaluation in evaluations
            if evaluation.admitted
        }
        for event_id in candidates_by_event:
            self._bump(state, f"proposals:{event_id}")
        self._bump(state, "proposals", len(candidates_by_event))

        decision = self.decision_engine.select_from_evaluations(evaluations)
        if decision is None:
            self.last_rejection = {
                "gate": "manual_abstain",
                "reason": "No candidate passed the calibrated gates",
            }
            return None

        self._bump(state, f"selected:{decision.event_id}")
        self._bump(state, "selected")
        self.last_rejection = None
        return self._build_signal(
            event=decision.event,
            reading=decision.reading,
            direction=decision.direction_label,
            confidence=decision.probability,
            calibrated=decision.calibrated,
            probability=decision.probability if decision.calibrated else None,
            expiry=decision.expiry_seconds,
            snapshot=snapshot,
            mode="manual",
            decision_details={
                "score": decision.score,
                "min_score": self.decision_engine.settings.min_score_for(level),
                "martingale_level": level,
                "evidence": dict(decision.evidence),
                "target_level": decision.target_level,
                "runway_atr": decision.runway_atr,
            },
        )

    def _emit_candidates(self, state: RuntimeState, evaluations) -> None:
        """Stream every evaluated candidate to the ledger, rejections included."""
        sink = getattr(state, "candidate_sink", None)
        if sink is None:
            return
        for evaluation in evaluations:
            event = evaluation.event
            try:
                pip_size = self.calibration.pip_size(event.asset)
            except (KeyError, ValueError):
                pip_size = 0.0
            try:
                sink(
                    timestamp=event.timestamp,
                    asset=event.asset,
                    entry_price=event.price,
                    pip_size=pip_size,
                    event_id=event.event_id,
                    event_direction=event.event_direction,
                    reading=evaluation.reading,
                    direction=evaluation.direction_label,
                    score=evaluation.score,
                    probability=evaluation.probability,
                    calibrated=evaluation.calibrated,
                    level=evaluation.level,
                    min_score=evaluation.min_score,
                    admitted=evaluation.admitted,
                    reason=evaluation.reason,
                    features=event.features,
                    available_features=event.available_features,
                    levels=event.levels,
                    chain=event.chain,
                    chain_prior=evaluation.chain_prior,
                    chain_threshold=evaluation.chain_threshold,
                    chain_node=evaluation.chain_node,
                    chain_samples=evaluation.chain_samples,
                    regime=evaluation.regime,
                )
            except Exception:
                # Ledger failures must never affect trading.
                continue

    def _generate_package_signal(
        self,
        events: list,
        snapshot: "MarketSnapshot",
        state: RuntimeState,
    ) -> Optional[Signal]:
        engine = self._package_engine
        if engine is None:
            return None
        if not getattr(snapshot.readiness, "tick_profiles_ready", False):
            self.last_rejection = {
                "gate": "trained_core_warming",
                "reason": "Trained package requires the seven-candle core tier",
            }
            return None
        run_source = str(getattr(state, "run_source", "live"))
        live_override_active = False
        if run_source == "live" and self._manifest_scope != "live":
            if not self.calibration.live_override:
                self.last_rejection = {
                    "gate": "trained_scope_blocked",
                    "reason": (
                        "Live mode requires promotion_scope='live'; manifest scope "
                        f"is {self._manifest_scope!r}. Set live_override=true with "
                        "a reason to trade anyway."
                    ),
                }
                return None
            live_override_active = True
            if not self._live_override_warned:
                logging.getLogger(__name__).warning(
                    "LIVE OVERRIDE: trading a %r-scoped trained package because "
                    "event_driven live_override is set. Reason: %s",
                    self._manifest_scope,
                    self.calibration.live_override_reason,
                )
                self._live_override_warned = True
        candidates = []
        disabled_regime: Optional[str] = None
        for event in events:
            try:
                prediction = engine.predict_direction(
                    event.features,
                    state.asset,
                    event=event,
                )
            except (ValueError, InsufficientFeatureData) as exc:
                self._bump(state, "abstain:directional_features_unavailable")
                self.last_rejection = {
                    "gate": "directional_features_unavailable",
                    "reason": str(exc),
                }
                continue
            regime_key = None
            regime_profile = None
            regime_lookup = getattr(engine, "regime_selection", None)
            if callable(regime_lookup):
                try:
                    regime_key, regime_profile = regime_lookup(
                        float(event.timestamp), event.features
                    )
                except (TypeError, ValueError):
                    regime_key, regime_profile = None, None
            if regime_profile is not None and regime_profile.get("enabled") is False:
                disabled_regime = regime_key or "unknown"
                self._bump(state, f"abstain:regime_disabled:{regime_key}")
                self.last_rejection = {
                    "gate": "regime_disabled",
                    "reason": f"Regime {regime_key or 'unknown'} is disabled by the package",
                }
                continue
            dead_band = (
                float(regime_profile.get("dead_band", engine.dead_band))
                if regime_profile is not None
                else float(engine.dead_band)
            )
            filter_threshold = (
                float(
                    regime_profile.get(
                        "filter_threshold", engine.filter_threshold
                    )
                )
                if regime_profile is not None
                else float(engine.filter_threshold)
            )
            location_policy = (
                regime_profile.get("location_policy")
                if regime_profile is not None
                else None
            )
            poc_3 = float(event.levels["poc_3"])
            for reading in READINGS_BY_EVENT.get(event.event_id, ()):
                direction = candidate_direction(
                    reading,
                    event.event_direction,
                    float(event.price),
                    poc_3,
                )
                if direction == 0:
                    continue
                try:
                    filter_result = self._filter_builder.build(
                        snapshot,
                        event.features,
                        event_id=event.event_id,
                        event_direction=event.event_direction,
                        trigger_level=event.trigger_level,
                        reading=reading,
                        side=direction,
                    )
                except (ValueError, InsufficientFeatureData) as exc:
                    self._bump(state, "abstain:filter_features_unavailable")
                    self.last_rejection = {
                        "gate": "filter_features_unavailable",
                        "reason": str(exc),
                    }
                    continue
                if location_policy is None:
                    adjustment = engine.location_adjustment(
                        filter_result.features,
                        reading,
                    )
                else:
                    try:
                        adjustment = engine.location_adjustment(
                            filter_result.features,
                            reading,
                            policy=location_policy,
                        )
                    except TypeError:
                        adjustment = engine.location_adjustment(
                            filter_result.features,
                            reading,
                        )
                filter_score = engine.predict_filter(
                    filter_result.features,
                    asset=state.asset,
                    side=direction,
                    up_score=prediction.up_score,
                    margin=prediction.margin,
                    readiness=filter_result.readiness,
                ) + adjustment
                threshold, relaxation = self._cadence.effective_threshold(
                    filter_threshold, float(event.timestamp)
                )
                passed = (
                    prediction.margin >= dead_band
                    and filter_score >= threshold
                )
                candidates.append(
                    {
                        "event": event,
                        "direction": direction,
                        "reading": reading,
                        "prediction": prediction,
                        "filter_result": filter_result,
                        "filter_score": float(filter_score),
                        "threshold": float(threshold),
                        "relaxation": float(relaxation),
                        "dead_band": float(dead_band),
                        "base_filter_threshold": float(filter_threshold),
                        "regime": regime_key,
                        "passed": passed,
                    }
                )
        if not candidates:
            if disabled_regime is not None:
                self.last_rejection = {
                    "gate": "regime_disabled",
                    "reason": f"Regime {disabled_regime} is disabled by the package",
                }
            else:
                self.last_rejection = {
                    "gate": "trained_no_decision",
                    "reason": "No valid trained candidate",
                }
            return None

        level = _martingale_level(state)
        evaluations = []
        for item in candidates:
            margin = float(item["prediction"].margin)
            if item["passed"]:
                reason = "passed"
            elif margin < item["dead_band"]:
                reason = "below_directional_dead_band"
            else:
                reason = "filter_veto"
            confidence = (
                item["prediction"].up_score
                if item["direction"] > 0
                else 1.0 - item["prediction"].up_score
            )
            decision = None
            if item["passed"]:
                decision = EventDecision(
                    event_id=int(item["event"].event_id),
                    reading=item["reading"],
                    direction=int(item["direction"]),
                    score=float(item["filter_score"]),
                    probability=float(confidence),
                    calibrated=False,
                    expiry_seconds=EVENT_EXPIRY_SECONDS,
                    trade_type=(
                        "continuation"
                        if item["reading"] == "continuation"
                        else "mean_reversion"
                    ),
                    evidence={},
                    target_level="",
                    runway_atr=0.0,
                    event=item["event"],
                )
            evaluations.append(
                CandidateEvaluation(
                    event=item["event"],
                    reading=item["reading"],
                    direction=int(item["direction"]),
                    score=float(item["filter_score"]),
                    probability=float(confidence),
                    calibrated=False,
                    admitted=bool(item["passed"]),
                    reason=reason,
                    evidence={},
                    decision=decision,
                    level=level,
                    min_score=float(item["threshold"]),
                    regime=item.get("regime"),
                )
            )
        self._emit_candidates(state, evaluations)
        self._register_chain_labels(
            state.asset, events, evaluations, state, self._chain_source(state)
        )

        admitted = [item for item in candidates if item["passed"]]
        best = max(
            admitted,
            key=lambda item: (
                item["filter_score"],
                item["prediction"].margin,
            ),
            default=None,
        )

        if best is None:
            self._bump(state, "abstain:filter_veto")
            self.last_rejection = {
                "gate": "filter_veto",
                "reason": "No candidate cleared the filter threshold",
            }
            return None

        self._cadence.record_trade(float(best["event"].timestamp))

        event = best["event"]
        confidence = (
            best["prediction"].up_score
            if best["direction"] > 0
            else 1.0 - best["prediction"].up_score
        )
        self._bump(state, f"selected:{event.event_id}")
        self._bump(state, "selected")
        self.last_rejection = None
        return self._build_signal(
            event=event,
            reading=best["reading"],
            direction="CALL" if best["direction"] > 0 else "PUT",
            confidence=max(0.01, min(0.99, float(confidence))),
            calibrated=False,
            probability=None,
            expiry=EVENT_EXPIRY_SECONDS,
            snapshot=snapshot,
            mode="trained",
            decision_details={
                "directional_up_score": best["prediction"].up_score,
                "directional_margin": best["prediction"].margin,
                "filter_score": best["filter_score"],
                "filter_threshold": best["threshold"],
                "filter_base_threshold": best["base_filter_threshold"],
                "directional_dead_band": best["dead_band"],
                "regime": best.get("regime"),
                "cadence_relaxation": best["relaxation"],
                "package_version": engine.version,
                "trained_package": True,
                "live_override": bool(live_override_active),
                "live_override_reason": (
                    self.calibration.live_override_reason
                    if live_override_active
                    else None
                ),
            },
        )

    def _build_signal(
        self,
        *,
        event: Any,
        reading: str,
        direction: str,
        confidence: float,
        calibrated: bool,
        probability: Optional[float],
        expiry: int,
        snapshot: "MarketSnapshot",
        mode: str,
        decision_details: dict,
    ) -> Signal:
        if int(expiry) != EVENT_EXPIRY_SECONDS:
            raise ValueError(
                "Event-driven signals use a fixed "
                f"{EVENT_EXPIRY_SECONDS}-second contract expiry; got {expiry}"
            )
        validity = max(
            1,
            min(int(self.calibration.signal_valid_for_seconds), int(expiry)),
        )
        quality = normalize_quality(
            confidence,
            calibrated=bool(calibrated),
            probability=probability,
        )
        trade_type = (
            "continuation" if reading == "continuation" else "mean_reversion"
        )
        context = {
            "asset": event.asset,
            "entry_price": event.price,
            "duration_seconds": int(expiry),
            "position_type": trade_type,
            "trade_type": trade_type,
            "setup_type": f"{direction}_{trade_type.upper()}",
            "event_id": int(event.event_id),
            "event_name": EVENT_TYPES[event.event_id],
            "reading": reading,
            "trigger_level": event.trigger_level,
            "event_direction": int(event.event_direction),
            "feature_schema_version": event.feature_schema_version,
            "features": dict(event.features),
            "available_features": sorted(event.available_features),
            "levels": dict(event.levels),
            "chain": dict(event.chain),
            "mode": mode,
            "confidence_is_calibrated_probability": quality.confidence_is_calibrated_probability,
            "probability": quality.probability,
            "risk_adjusted_edge": quality.risk_adjusted_edge,
            "risk_score": quality.risk_score,
            "signal_valid_for_seconds": validity,
            "signal_expires_at": event.timestamp + validity,
            "hour_auction": snapshot.hour_auction.to_dict(),
            "snapshot_readiness": snapshot.readiness.to_dict(),
            "snapshot_provenance": snapshot.provenance.to_dict(),
            "structure": snapshot.structure.to_dict(),
        }
        chain_context = dict(event.chain)
        chain_policy = (
            self.decision_engine.chain_policy
            if self.decision_engine is not None
            else None
        )
        if chain_policy is not None:
            level = int(decision_details.get("martingale_level", 1) or 1)
            decision = chain_policy.evaluate(event.chain, level)
            chain_context.update(
                {
                    "prior": decision.prior,
                    "threshold": decision.threshold,
                    "node": decision.node,
                    "samples": decision.samples,
                    "reason": decision.reason,
                }
            )
        context["chain"] = chain_context
        context.update(decision_details)
        return Signal(
            direction=direction,
            asset=event.asset,
            entry_price=event.price,
            duration_seconds=int(expiry),
            confidence=quality.confidence,
            probability=quality.probability,
            risk_score=quality.risk_score,
            risk_adjusted_edge=quality.risk_adjusted_edge,
            confidence_is_calibrated_probability=quality.confidence_is_calibrated_probability,
            setup_type=f"{direction}_{trade_type.upper()}",
            trigger_context=event.trigger_level,
            reasons=[
                EVENT_TYPES[event.event_id],
                reading,
                f"mode={mode}",
            ],
            invalidations=[],
            timestamp=event.timestamp,
            signal_valid_for_seconds=validity,
            signal_expires_at=event.timestamp + validity,
            trade_type=trade_type,
            context_snapshot=context,
        )

    @staticmethod
    def _bump(state: RuntimeState, key: str, amount: int = 1) -> None:
        if state is None:
            return
        funnel = getattr(state, "event_funnel", None)
        if funnel is None:
            funnel = {}
            state.event_funnel = funnel
        funnel[key] = int(funnel.get(key, 0)) + amount


def decision_event(events: list, decision: EventDecision) -> Any:
    """Deprecated helper retained for callers that pass events explicitly."""
    if decision.event is not None:
        return decision.event
    for event in events:
        if int(event.event_id) == int(decision.event_id):
            return event
    return events[0]


__all__ = ["TriggerEngine"]


def _martingale_level(state: Any) -> int:
    """Read the current martingale level from runtime state (default 1)."""
    try:
        return max(1, int(getattr(state, "martingale_level", 1) or 1))
    except (TypeError, ValueError):
        return 1
