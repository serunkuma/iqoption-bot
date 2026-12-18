"""Selectable direct-signal model for C5-C8 auction events."""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping, Optional

from engines.contracts import RuntimeState, Signal, TickData
from engines.events.reason_codes import normalize_reason_codes, reason_codes_from_text

from .calibration import EventDrivenCalibration
from .context_card import (
    ContextCardPolicy,
    build_context_card,
    build_event_context,
    collect_source_ticks,
)
from .contract import (
    EVENT_EXPIRY_SECONDS,
    SUPPORTED_TRAINED_PACKAGE_SCHEMA_VERSIONS,
    SUPPORTED_V4_PACKAGE_SCHEMA_VERSIONS,
    TRAINED_PACKAGE_SCHEMA_VERSION_V5,
)
from .decision import (
    CandidateEvaluation,
    EventDecision,
    WeightedDecisionEngine,
)
from .event_detector import EventDetector
from .feature_schema import EVENT_TYPES, READINGS_BY_EVENT
from .path_features import path_context_from_source
from .filter_features import FilterFeatureBuilder
from .package_inference import TrainedPackageEngine
from .v5_features import build_v5_features
from .v5_package import TrainedPackageEngineV5
from .manual_decision import cooldown_active, cooldown_key
from .playbook_matcher import (
    PlaybookMatcher,
    build_playbook_matcher,
    probability_admission,
    probability_bands_for_settings,
)
from .scorecard_v2 import (
    band_score_cutoffs,
    validate_profile_band_table,
    validate_v2_band_table,
)
from engines.risk.condition import ConditionRiskController
from .reentry import CHAIN_NONE, ReentryPolicy
from .trade_classification import (
    CANDIDATE_POLICY_FULL,
    candidate_direction,
    candidate_readings,
)
from .features import EventFeatureBuilder, InsufficientFeatureData
from .tick_walk import summarize_tick_walk
from engines.signal.quality import normalize_quality

if TYPE_CHECKING:
    from engines.data.feature_builder import MarketSnapshot

LOGGER = logging.getLogger(__name__)

SIGNAL_CONFLICT_MIN_GAP = 2.0


def _rank_from_card(
    card: Optional[Mapping[str, Any]],
    score: Any = None,
    probability: Any = None,
    *,
    use_scorecard: bool = True,
) -> tuple[float, str, Optional[Mapping[str, Any]]]:
    decision = (card or {}).get("playbook_decision") if isinstance(card, Mapping) else None
    if use_scorecard and isinstance(decision, Mapping):
        scorecard = decision.get("scorecard") or {}
        if scorecard.get("total_score") is not None and decision.get("playbook_id"):
            return float(scorecard.get("total_score")), "playbook_scorecard", scorecard
    try:
        if probability is not None:
            return float(probability) * 17.0, "probability_scaled", None
    except (TypeError, ValueError):
        pass
    try:
        if score is not None:
            return float(score) * 17.0, "score_scaled", None
    except (TypeError, ValueError):
        pass
    return 0.0, "unscored", None


def _select_clear_winner(items: list[dict], min_gap: float = SIGNAL_CONFLICT_MIN_GAP) -> dict:
    ordered = sorted(
        items,
        key=lambda item: (-float(item.get("rank_score", 0.0)), str(item.get("key"))),
    )
    if not ordered:
        return {
            "clear": False,
            "winner": None,
            "runner_up": None,
            "gap": None,
            "gate": None,
            "ranked": [],
        }
    top = ordered[0]
    if len(ordered) == 1:
        return {
            "clear": True,
            "winner": top,
            "runner_up": None,
            "gap": None,
            "gate": None,
            "ranked": ordered,
        }
    second = ordered[1]
    gap = float(top.get("rank_score", 0.0)) - float(second.get("rank_score", 0.0))
    within = [
        item
        for item in ordered[1:]
        if gap < float(min_gap) - 1e-9
        and float(top.get("rank_score", 0.0)) - float(item.get("rank_score", 0.0))
        < float(min_gap) - 1e-9
    ]
    if not within:
        return {
            "clear": True,
            "winner": top,
            "runner_up": second,
            "gap": gap,
            "gate": None,
            "ranked": ordered,
        }
    conflict = any(
        str(item.get("direction") or "").upper()
        != str(top.get("direction") or "").upper()
        for item in within
    )
    gate = "signal_conflict" if conflict else "no_clear_signal"
    return {
        "clear": False,
        "winner": None,
        "runner_up": second,
        "gap": gap,
        "gate": gate,
        "ranked": ordered,
    }


def _scorecard_scores(
    card: Optional[Mapping[str, Any]],
    score: Any,
    probability: Any,
) -> dict[str, Any]:
    decision = (card or {}).get("playbook_decision") if isinstance(card, Mapping) else None
    if isinstance(decision, Mapping):
        scorecard = decision.get("scorecard") or {}
        axes = scorecard.get("axes") or {}
        scores: dict[str, Any] = {
            "axes": {
                str(axis_id): int((axis or {}).get("score", 0) or 0)
                for axis_id, axis in axes.items()
            },
            "total": scorecard.get("total_score"),
            "max": scorecard.get("total_max"),
            "min_total": scorecard.get("min_total"),
            "calibrated": True,
        }
        return scores
    return {
        "axes": {},
        "total": None,
        "max": None,
        "min_total": None,
        "manual_score": score,
        "probability": probability,
        "calibrated": False,
    }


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
        self.decision_engine: Optional[WeightedDecisionEngine] = None
        if calibration.mode == "manual":
            self.decision_engine = self._build_decision_engine(calibration)
        self._trained_engine: Optional[Any] = None
        self._trained_asset: Optional[str] = None
        self._package_engine: Optional[TrainedPackageEngine] = None
        self._manifest_scope: Optional[str] = None
        self._manifest_path: Optional[str] = None
        self._filter_builder = FilterFeatureBuilder()
        self._recent: dict[tuple, float] = {}
        self.last_rejection: Optional[dict[str, str]] = None
        self._live_override_warned = False
        self._reentry_policy = ReentryPolicy(
            getattr(calibration, "reentry_chain", CHAIN_NONE)
        )
        self._shadow_position: Optional[dict[str, Any]] = None
        #: Last-resort band table; a manual profile may carry its own data-derived bands.
        self._global_probability_bands = probability_bands_for_settings(settings)
        self._probability_bands = self._bands_for(calibration)
        self.playbook_matcher: Optional[PlaybookMatcher] = (
            build_playbook_matcher(
                settings,
                profile_calibration=getattr(calibration, "profile_calibration", None),
                probability_bands=self._probability_bands,
            )
            if settings is not None
            else None
        )
        self.last_playbook_decision: Optional[dict[str, Any]] = None
        # Static pinned profile metadata; never replaced during a run.
        self._manual_profile_meta: Optional[dict[str, Any]] = (
            self._static_profile_meta(calibration)
            if calibration.mode == "manual"
            else None
        )
        self._trained_profile_meta: Optional[dict[str, Any]] = (
            self._static_trained_profile_meta(calibration)
            if calibration.mode == "trained"
            else None
        )
        # Shared static condition-risk controller/state for this trigger/run.
        self._condition_controller = ConditionRiskController(
            getattr(calibration, "condition_risk", None) or {}
        )

    def _static_profile_meta(self, calibration: Any) -> Dict[str, Any]:
        fit_meta = getattr(calibration, "fit_metadata", None) or {}
        profile_id = (
            getattr(calibration, "profile_id", None)
            or fit_meta.get("profile_id")
            or fit_meta.get("profile_spec")
            or "manual-static"
        )
        meta: Dict[str, Any] = {
            "profile_id": str(profile_id),
            "static": True,
            "selection_reason": "startup_pinned",
        }
        if isinstance(fit_meta, Mapping):
            for key in ("asset", "source_split", "provenance", "payout", "breakeven"):
                if fit_meta.get(key) is not None:
                    meta[key] = fit_meta.get(key)
        sources = getattr(calibration, "sources", ()) or ()
        if sources:
            path = Path(str(sources[-1]))
            meta["calibration_path"] = str(path)
            try:
                meta["calibration_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                pass
        return meta

    def _static_trained_profile_meta(self, calibration: Any) -> Dict[str, Any]:
        tier = getattr(calibration, "trained_tier", None)
        profile_id = getattr(calibration, "trained_profile_id", None)
        admission = getattr(calibration, "trained_admission", None)
        if not tier and not profile_id and not admission:
            return {}
        meta: Dict[str, Any] = {
            "profile_id": str(profile_id or tier or "trained-tier"),
            "tier": tier,
            "static": True,
            "selection_reason": "startup_pinned",
            "admission": (
                dict(admission) if isinstance(admission, Mapping) else {}
            ),
            "signal_cooldown_seconds": float(
                getattr(calibration, "signal_cooldown_seconds", 60.0)
            ),
        }
        condition_risk = getattr(calibration, "condition_risk", None)
        if isinstance(condition_risk, Mapping) and condition_risk.get("profile_id"):
            meta["risk_profile_id"] = condition_risk.get("profile_id")
        return meta

    def update_from_context(self, tick: TickData, state: RuntimeState) -> None:
        """Resolve hypothetical condition shadows, then the reentry shadow."""
        tick_time = float(getattr(tick, "timestamp_ms", 0) or 0) / 1000.0
        price = float(getattr(tick, "current_price", 0.0) or 0.0)
        if tick_time > 0.0 and price > 0.0 and self._condition_controller.enabled:
            for outcome in self._condition_controller.resolve_shadows(tick_time, price):
                if outcome == "win":
                    self._bump(state, "condition_shadow:win")
                elif outcome == "loss":
                    self._bump(state, "condition_shadow:loss")
        position = self._shadow_position
        if position is None:
            return
        if tick_time <= 0.0 or tick_time < float(position["expiry"]):
            return
        side = int(position["side"])
        entry = float(position["entry_price"])
        win = (side > 0 and price > entry) or (side < 0 and price < entry)
        self._shadow_position = None
        confirmed = self._reentry_policy.record_shadow(bool(win))
        self._bump(state, "shadow:win" if win else "shadow:loss")
        if confirmed:
            self._bump(state, "shadow:confirmed")
        return None

    def reset_runtime_state(self) -> None:
        """Forget pre-gap market state after a feed stall/reload."""

        self.detector = EventDetector(self.calibration.detector)
        self.feature_builder = EventFeatureBuilder()
        self._filter_builder = FilterFeatureBuilder()
        self._recent.clear()
        self._shadow_position = None
        if self._reentry_policy.enabled:
            self._reentry_policy.reset_shadow_progress()

    def on_trade_settled(self, trade: Any) -> None:
        """Update static condition-risk state, then the re-entry chain."""
        context = getattr(trade, "signal_context", None) or {}
        condition = context.get("condition") if isinstance(context, Mapping) else None
        if isinstance(condition, Mapping):
            outcome = str(getattr(trade, "outcome", None) or "").lower()
            if outcome in ("win", "loss", "draw"):
                profit_raw = getattr(trade, "profit", None)
                if profit_raw is None:
                    stake = float(getattr(trade, "stake", 0.0) or 0.0)
                    profit = (
                        stake
                        if outcome == "win"
                        else -stake
                        if outcome == "loss"
                        else 0.0
                    )
                else:
                    profit = float(profit_raw)
                timestamp = float(
                    getattr(trade, "settlement_time", 0.0)
                    or getattr(trade, "entry_time", 0.0)
                    or 0.0
                )
                self._condition_controller.record_settlement(
                    condition,
                    outcome=outcome,
                    profit=profit,
                    timestamp=timestamp,
                )
        if not self._reentry_policy.enabled:
            return
        outcome = str(getattr(trade, "outcome", None) or "").lower()
        if outcome not in ("win", "loss", "draw"):
            return
        direction = str(getattr(trade, "direction", "") or "").upper()
        side = 1 if direction == "CALL" else -1 if direction == "PUT" else None
        context = getattr(trade, "signal_context", None) or {}
        raw_event = context.get("event_id")
        try:
            event_id = int(raw_event) if raw_event is not None else None
        except (TypeError, ValueError):
            event_id = None
        raw_trigger = context.get("trigger_level")
        trigger_level = str(raw_trigger) if raw_trigger is not None else None
        self._reentry_policy.record_placed(
            outcome,
            side=side,
            event_id=event_id,
            trigger_level=trigger_level,
        )

    def generate_signal(
        self,
        *,
        tick: TickData,
        state: RuntimeState,
    ) -> Optional[Signal]:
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

        self.last_playbook_decision = None
        events = self.detector.detect(state.asset, snapshot.source, result)
        if not events:
            self.last_rejection = {"gate": "no_event", "reason": "No auction event fired"}
            return None
        for event in events:
            self._bump(state, f"matched:{event.event_id}")
        self._bump(state, "matched", len(events))

        if self.calibration.mode == "trained":
            signal = self._generate_trained_signal(events, snapshot, state)
        else:
            signal = self._generate_manual_signal(events, snapshot, state)
        return signal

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
        schema = artifact_metadata.get("artifact_schema_version")
        if schema == TRAINED_PACKAGE_SCHEMA_VERSION_V5:
            self._package_engine = TrainedPackageEngineV5(package_dir, asset)
            self._trained_engine = self._package_engine
            self._trained_asset = asset
            return self._package_engine
        if schema in SUPPORTED_V4_PACKAGE_SCHEMA_VERSIONS:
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
        if isinstance(engine, (TrainedPackageEngine, TrainedPackageEngineV5)):
            return self._generate_package_signal(events, snapshot, state)
        if self._condition_controller.enabled:
            self.last_rejection = {
                "gate": "trained_risk_profile_requires_package",
                "reason": (
                    "Legacy trained inference cannot apply the pinned condition "
                    "risk profile; use a v4/v5 trained package"
                ),
            }
            return None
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

    def _bands_for(self, calibration: Any) -> list[dict[str, Any]]:
        own = getattr(calibration, "probability_bands", None)
        if own:
            try:
                if getattr(calibration, "profile_calibration", None):
                    return validate_profile_band_table(
                        [dict(band) for band in own]
                    )
                return validate_v2_band_table([dict(band) for band in own])
            except ValueError:
                LOGGER.warning(
                    "Ignoring invalid probability_bands on calibration; "
                    "using the canonical v2 global 8-band table"
                )
        return self._global_probability_bands

    def _override_playbook_band(
        self,
        decision: Optional[dict[str, Any]],
        band_id: str,
        admission: str,
        probability: Optional[float] = None,
    ) -> None:
        """Make playbook sizing follow the active profile's v2 8-band table."""
        if not isinstance(decision, dict):
            return
        sizing_raw = decision.get("sizing")
        if not isinstance(sizing_raw, Mapping):
            return
        sizing = dict(sizing_raw)
        selected = next(
            (
                band
                for band in self._probability_bands
                if str(band.get("id") or "") == str(band_id)
            ),
            None,
        )
        cap = float(selected.get("cap", 1.0)) if selected is not None else 1.0
        if admission == "deny":
            cap = 1.0
        sizing.update(
            {
                "band_id": band_id,
                "probability_band": band_id,
                "admission": admission,
                "band_cap": cap,
                "raw_band_cap": cap,
            }
        )
        if probability is not None:
            sizing["probability_used"] = round(float(probability), 6)
            sizing["probability_estimate"] = round(float(probability), 6)
        if admission == "deny":
            sizing["conviction"] = 0.0
        decision["sizing"] = sizing
        risk = decision.get("risk_expectancy")
        if isinstance(risk, Mapping):
            updated = dict(risk)
            updated.update(
                {
                    "probability_band": band_id,
                    "admission": admission,
                    "band_cap": cap,
                    "conviction": sizing.get("conviction"),
                }
            )
            if probability is not None:
                updated["probability_used"] = round(float(probability), 6)
                updated["probability_estimate"] = round(float(probability), 6)
            decision["risk_expectancy"] = updated
        scorecard_block = decision.get("scorecard")
        if isinstance(scorecard_block, Mapping) and self.playbook_matcher is not None:
            playbook_id = decision.get("playbook_id")
            playbook = next(
                (
                    item
                    for item in self.playbook_matcher.playbooks
                    if str(item.get("id")) == str(playbook_id)
                ),
                None,
            )
            if playbook is not None:
                updated_score = dict(scorecard_block)
                updated_score["band_score_cutoffs"] = band_score_cutoffs(
                    self.playbook_matcher.bundle.scorecard,
                    playbook,
                    self._probability_bands,
                    getattr(self.calibration, "profile_calibration", None) or None,
                )
                decision["scorecard"] = updated_score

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

        self._condition_controller.roll(
            float(getattr(snapshot, "event_timestamp", 0.0) or 0.0)
        )
        level = _martingale_level(state)
        # Compute the causal 180s tick walk once for the snapshot and let the
        # decision engine evaluate direction-specific walk evidence.
        source_ticks: list = []
        try:
            source_ticks = collect_source_ticks(getattr(snapshot, "source", None))
        except Exception:
            source_ticks = []
        candle_context = getattr(snapshot, "candle_context", None)
        snapshot_atr3 = getattr(candle_context, "atr_3", None)

        def walk_provider(event: Any, direction: int) -> Optional[dict[str, Any]]:
            if not source_ticks:
                return None
            levels = getattr(event, "levels", None) or {}
            atr7 = levels.get("atr_7")
            atr3 = snapshot_atr3 if snapshot_atr3 is not None else atr7
            return summarize_tick_walk(
                source_ticks,
                trigger_time=float(getattr(event, "timestamp", 0.0) or 0.0),
                side=direction,
                atr3=atr3,
                atr7=atr7,
                window_seconds=180.0,
            )

        evaluations = self.decision_engine.evaluate_all(
            tuple(events), level=level, walk_provider=walk_provider
        )
        contexts = self._event_contexts(snapshot, events)
        gate = getattr(self.calibration, "context_card_gate", None)
        gated: list[CandidateEvaluation] = []
        for evaluation in evaluations:
            card = self._safe_context_card(
                snapshot,
                evaluation.event,
                context=contexts.get(id(evaluation.event)),
                reading=evaluation.reading,
                direction=evaluation.direction_label,
                mode="manual",
                model_opinion={
                    "manual": {
                        "mode": "manual",
                        "score": evaluation.score,
                        "calibrated": bool(evaluation.calibrated),
                        "probability": (
                            evaluation.probability if evaluation.calibrated else None
                        ),
                        "min_score": evaluation.min_score,
                        "level": evaluation.level,
                        "admitted": bool(evaluation.admitted),
                        "reason": evaluation.reason,
                        "evidence": dict(evaluation.evidence or {}),
                        "note": (
                            "manual weighted score; descriptive unless calibrated"
                        ),
                    }
                },
            )
            gate_failures: list[str] = []
            v2_candidate = bool(
                self.playbook_matcher is not None
                and evaluation.direction in (-1, 1)
                and evaluation.direction_label is not None
            )
            if (
                gate is not None
                and getattr(gate, "enabled", False)
                and (evaluation.decision is not None or v2_candidate)
            ):
                if card is None:
                    gate_failures = ["context_veto:context_card_unavailable"]
                else:
                    gate_failures = list(gate.evaluate(card))
            matcher_failures: list[str] = []
            playbook_decision = None
            if card is not None and self.playbook_matcher is not None:
                playbook_decision = self._evaluate_playbook(
                    event=evaluation.event,
                    reading=evaluation.reading,
                    direction=evaluation.direction_label,
                    card=card,
                    state=state,
                    probability_override=None,
                    probability_source=None,
                )
                if (
                    self.playbook_matcher.mode == "enforce"
                    and (evaluation.decision is not None or v2_candidate)
                    and playbook_decision is not None
                    and not playbook_decision.get("eligible")
                ):
                    matcher_failures.append(
                        f"playbook_{playbook_decision.get('decision')}"
                    )
            # v2 hard cut: manual probability is the deterministic scorecard
            # table lookup (after the family integer offset). Legacy fitted
            # manual curves are not consumed when the v2 matcher is active.
            manual_probability: Optional[float] = (
                evaluation.probability if evaluation.calibrated else None
            )
            if v2_candidate:
                manual_probability = None
                if isinstance(playbook_decision, Mapping):
                    raw_probability = playbook_decision.get("probability_estimate")
                    if raw_probability is not None:
                        manual_probability = float(raw_probability)
            condition_score = evaluation.score
            if v2_candidate and isinstance(playbook_decision, Mapping):
                scorecard_block = playbook_decision.get("scorecard")
                if isinstance(scorecard_block, Mapping) and scorecard_block.get(
                    "effective_score"
                ) is not None:
                    condition_score = float(scorecard_block["effective_score"])
            # Shared static condition-risk envelope on the causal card.
            condition_result = self._condition_controller.evaluate(
                card or {},
                probability=manual_probability,
                score=condition_score,
            )
            condition_action = str(condition_result.get("action") or "allow")
            condition_policy = (
                condition_result.get("policy")
                if isinstance(condition_result.get("policy"), Mapping)
                else {}
            )
            condition_key = str(condition_result.get("key") or "default")
            condition_waiting = bool(condition_result.get("waiting"))
            condition_record = condition_result.get("record")
            if isinstance(card, dict) and condition_record is not None:
                card["condition_risk"] = condition_record
            if condition_waiting and int(evaluation.direction) in (-1, 1):
                self._condition_controller.schedule_shadow(
                    key=condition_key,
                    event=evaluation.event,
                    direction=int(evaluation.direction),
                )
            condition_failures: list[str] = list(
                condition_result.get("failures") or []
            )
            band_failures: list[str] = []
            if evaluation.decision is not None or v2_candidate:
                band_id, admission = probability_admission(
                    manual_probability, self._probability_bands
                )
                self._override_playbook_band(
                    playbook_decision,
                    band_id,
                    admission,
                    probability=manual_probability,
                )
                if admission == "deny":
                    band_failures.append(
                        "below_breakeven"
                        if band_id != "unknown"
                        else "probability_unknown"
                    )
            failures = (
                gate_failures
                + condition_failures
                + matcher_failures
                + band_failures
            )
            # Execution/availability gates shared with the trained path:
            # cooldown, open-trade occupancy, and re-entry chain/probation.
            if not failures and (evaluation.decision is not None or v2_candidate):
                event = evaluation.event
                now = float(getattr(event, "timestamp", 0.0) or 0.0)
                cooldown_seconds = float(
                    getattr(self.calibration, "signal_cooldown_seconds", 60.0)
                )
                if condition_action == "cautious" and not condition_waiting:
                    cooldown_seconds *= max(
                        0.0,
                        float(condition_policy.get("cooldown_multiplier", 1.0) or 1.0),
                    )
                cooling = cooldown_active(
                    now,
                    self._recent,
                    event_id=event.event_id,
                    trigger_level=event.trigger_level,
                    cooldown_seconds=cooldown_seconds,
                )
                if cooling:
                    failures.append("cooldown")
                elif bool(getattr(state, "active_trade", None)):
                    failures.append("open_trade")
                elif self._reentry_policy.enabled:
                    policy = self._reentry_policy
                    if self._shadow_position is not None or policy.shadow_active:
                        failures.append("shadow_probation")
                    else:
                        probability = evaluation.probability
                        if probability is None and playbook_decision is not None:
                            probability = (
                                (playbook_decision.get("sizing") or {}).get(
                                    "probability_used"
                                )
                                or playbook_decision.get("probability_estimate")
                            )
                        chain_failure = policy.check_candidate(
                            side=int(evaluation.direction),
                            event_id=int(event.event_id),
                            trigger_level=str(event.trigger_level),
                            probability=float(probability or 0.0),
                            raw_score=float(probability or 0.0),
                        )
                        if chain_failure is not None:
                            failures.append(f"reentry_chain_{chain_failure}")
            if failures:
                reason = ";".join(failures)
                if card is not None:
                    if gate_failures:
                        card["context_gate_failures"] = gate_failures
                    manual = card.setdefault("model_opinion", {}).setdefault("manual", {})
                    manual["admitted"] = False
                    manual["reason"] = reason
                    if gate_failures:
                        manual["gate_failures"] = gate_failures
                evaluation = replace(
                    evaluation,
                    admitted=False,
                    reason=reason,
                    decision=None,
                    probability=(
                        manual_probability
                        if v2_candidate and manual_probability is not None
                        else evaluation.probability
                    ),
                    calibrated=(
                        True
                        if v2_candidate and manual_probability is not None
                        else evaluation.calibrated
                    ),
                    score=(
                        condition_score
                        if v2_candidate and condition_score is not None
                        else evaluation.score
                    ),
                    context_card=card,
                )
                if gate_failures:
                    self._bump(state, "abstain:context_card")
                elif any(
                    item == "condition_policy_wait"
                    or item.startswith("condition_risk_")
                    or item == "condition_wait"
                    for item in condition_failures
                ):
                    self._bump(state, "abstain:condition_wait")
                elif "condition_cautious" in condition_failures:
                    self._bump(state, "abstain:condition_cautious")
                elif matcher_failures:
                    self._bump(state, "abstain:playbook")
                elif "below_breakeven" in failures:
                    self._bump(state, "abstain:below_breakeven")
                elif "probability_unknown" in failures:
                    self._bump(state, "abstain:probability_unknown")
                elif "cooldown" in failures:
                    self._bump(state, "abstain:cooldown")
                elif "open_trade" in failures:
                    self._bump(state, "abstain:open_trade")
                elif any(item.startswith("reentry_chain") for item in failures):
                    self._bump(state, "abstain:reentry_chain")
                else:
                    self._bump(state, "abstain:shadow_probation")
            else:
                if v2_candidate and manual_probability is not None:
                    scorecard_block = (
                        playbook_decision.get("scorecard")
                        if isinstance(playbook_decision, Mapping)
                        else None
                    )
                    v2_score = (
                        float(scorecard_block.get("effective_score"))
                        if isinstance(scorecard_block, Mapping)
                        and scorecard_block.get("effective_score") is not None
                        else float(evaluation.score or 0.0)
                    )
                    base_decision = evaluation.decision
                    if base_decision is not None:
                        decision_obj = replace(
                            base_decision,
                            score=v2_score,
                            probability=float(manual_probability),
                            calibrated=True,
                        )
                    else:
                        decision_obj = EventDecision(
                            event_id=int(evaluation.event.event_id),
                            reading=evaluation.reading,
                            direction=int(evaluation.direction),
                            score=v2_score,
                            probability=float(manual_probability),
                            calibrated=True,
                            expiry_seconds=int(
                                getattr(self.calibration, "expiry_seconds", 60)
                                or 60
                            ),
                            trade_type=(
                                "continuation"
                                if evaluation.reading == "continuation"
                                else "mean_reversion"
                            ),
                            evidence=dict(evaluation.evidence or {}),
                            target_level="",
                            runway_atr=0.0,
                            event=evaluation.event,
                        )
                    evaluation = replace(
                        evaluation,
                        admitted=True,
                        reason="passed",
                        probability=float(manual_probability),
                        calibrated=True,
                        score=v2_score,
                        decision=decision_obj,
                        context_card=card,
                    )
                else:
                    evaluation = replace(evaluation, context_card=card)
            gated.append(evaluation)
        evaluations = gated
        candidate_ids = self._emit_candidates(state, evaluations)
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

        manual_items: list[dict] = []
        for index, evaluation in enumerate(evaluations):
            card = (
                evaluation.context_card
                if isinstance(evaluation.context_card, Mapping)
                else {}
            )
            use_scorecard_rank = (
                self.playbook_matcher is not None
                and self.playbook_matcher.mode == "enforce"
            )
            rank_score, rank_source, _ = _rank_from_card(
                card,
                evaluation.score,
                evaluation.probability,
                use_scorecard=use_scorecard_rank,
            )
            manual_items.append(
                {
                    "key": index,
                    "candidate_id": candidate_ids.get(id(evaluation)),
                    "event": evaluation.event,
                    "reading": evaluation.reading,
                    "direction": evaluation.direction_label,
                    "score": evaluation.score,
                    "probability": evaluation.probability,
                    "calibrated": bool(evaluation.calibrated),
                    "admitted": bool(evaluation.admitted and evaluation.decision is not None),
                    "reason": evaluation.reason,
                    "context_card": card,
                    "evaluation": evaluation,
                    "rank_score": rank_score,
                    "rank_source": rank_source,
                }
            )
        ranked_manual_items = sorted(
            manual_items,
            key=lambda item: (-float(item.get("rank_score", 0.0)), str(item.get("key"))),
        )
        admitted_items = [item for item in manual_items if item["admitted"]]
        # Shadow/off playbook modes must not change order selection: they
        # keep the same probability/score ranking the engine would use without
        # the playbook. Only enforce mode lets the scorecard rank candidates.
        competition_enabled = bool(admitted_items) and (
            (self.playbook_matcher is not None and self.playbook_matcher.mode == "enforce")
            or getattr(state, "decision_sink", None) is not None
        )
        if competition_enabled:
            competition = _select_clear_winner(admitted_items)
        else:
            legacy_decision = self.decision_engine.select_from_evaluations(evaluations)
            winner_item = None
            if legacy_decision is not None:
                for item in manual_items:
                    evaluation = item["evaluation"]
                    if evaluation.decision is legacy_decision or (
                        evaluation.decision is not None
                        and evaluation.reading == legacy_decision.reading
                        and evaluation.direction == legacy_decision.direction
                        and evaluation.event is legacy_decision.event
                    ):
                        winner_item = item
                        break
            competition = {
                "clear": winner_item is not None,
                "winner": winner_item,
                "ranked": ranked_manual_items,
                "gate": None,
                "gap": None,
            }
        if not admitted_items:
            reasons = [str(item.get("reason") or "") for item in manual_items]
            if any("cooldown" in reason for reason in reasons):
                rejection_gate = "cooldown"
                rejection_reason = "Candidate suppressed by the signal cooldown"
            elif any("open_trade" in reason for reason in reasons):
                rejection_gate = "open_trade"
                rejection_reason = "A trade is already open"
            elif any("reentry_chain" in reason for reason in reasons):
                rejection_gate = "reentry_chain"
                rejection_reason = "Candidates skipped by the re-entry chain"
            elif any("playbook_" in reason for reason in reasons):
                rejection_gate = "playbook"
                rejection_reason = "Candidates rejected by the playbook matcher gate"
            elif any("context_veto" in reason for reason in reasons):
                rejection_gate = "context_card"
                rejection_reason = "Candidates rejected by the context card gate"
            elif any("condition" in reason for reason in reasons):
                rejection_gate = "condition_risk"
                rejection_reason = "Candidates paused or tightened by the condition risk envelope"
            elif any("below_breakeven" in reason for reason in reasons):
                rejection_gate = "probability_band"
                rejection_reason = "Candidates below the breakeven probability band"
            elif any("probability_unknown" in reason for reason in reasons):
                rejection_gate = "probability_unknown"
                rejection_reason = "Candidates had no probability estimate"
            else:
                rejection_gate = "manual_abstain"
                rejection_reason = "No candidate passed the calibrated gates"
            self.last_rejection = {
                "gate": rejection_gate,
                "reason": rejection_reason,
            }
            self._record_decisions(
                state, manual_items, selected_key=None, competition=competition
            )
            return None
        if not competition["clear"]:
            gate = str(competition["gate"] or "no_clear_signal")
            self._bump(state, f"abstain:{gate}")
            self.last_rejection = {
                "gate": gate,
                "reason": (
                    "Signal conflict: competing candidates conflict and no clear winner exists"
                    if gate == "signal_conflict"
                    else "No clear winning signal; staying out"
                ),
            }
            self._record_decisions(
                state, manual_items, selected_key=None, competition=competition
            )
            return None
        if competition.get("winner") is None:
            self.last_rejection = {
                "gate": "manual_abstain",
                "reason": "No candidate passed the calibrated gates",
            }
            self._record_decisions(
                state, manual_items, selected_key=None, competition=competition
            )
            return None
        winner = competition["winner"]
        selected_eval = winner["evaluation"]
        decision = selected_eval.decision
        selected_card = selected_eval.context_card
        if decision is None:
            self.last_rejection = {
                "gate": "manual_abstain",
                "reason": "Selected candidate had no decision",
            }
            self._record_decisions(
                state, manual_items, selected_key=None, competition=competition
            )
            return None

        self._record_decisions(
            state,
            manual_items,
            selected_key=winner["key"],
            competition=competition,
        )
        self._recent[
            cooldown_key(decision.event.event_id, decision.event.trigger_level)
        ] = float(decision.event.timestamp)
        self._bump(state, f"selected:{decision.event_id}")
        self._bump(state, "selected")
        self.last_rejection = None
        details = {
            "candidate_id": winner.get("candidate_id"),
            "score": decision.score,
            "min_score": self.decision_engine.settings.min_score_for(level),
            "martingale_level": level,
            "evidence": dict(decision.evidence),
            "target_level": decision.target_level,
            "runway_atr": decision.runway_atr,
            "profile": dict(self._manual_profile_meta or {}),
        }
        if selected_card is not None:
            details["context_card"] = selected_card
            if isinstance(selected_card, dict) and selected_card.get(
                "playbook_decision"
            ) is not None:
                details["playbook_decision"] = selected_card["playbook_decision"]
            if isinstance(selected_card, dict) and selected_card.get(
                "condition_risk"
            ) is not None:
                details["condition"] = selected_card["condition_risk"]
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
            decision_details=details,
        )

    def _build_decision_engine(self, calibration: Any) -> WeightedDecisionEngine:
        weights = calibration.weights
        if not weights and getattr(calibration, "profile_calibration", None):
            # A v2 scorecard profile carries no legacy rubric weights.  The
            # weighted engine is still used to enumerate candidate readings
            # and direction; admission comes from the profile calibration.
            weights = {
                int(event_id): {
                    str(reading): {"location": 1.0}
                    for reading in READINGS_BY_EVENT[int(event_id)]
                }
                for event_id in EVENT_TYPES
            }
        return WeightedDecisionEngine(
            settings=calibration.decision,
            caps=calibration.evidence_caps,
            weights=weights,
            curve=calibration.calibration,
            expiry_seconds=calibration.expiry_seconds,
            allowed_families=getattr(calibration, "allowed_families", ()),
        )

    def _context_policy(self) -> ContextCardPolicy:
        policy = getattr(self.calibration, "context_card_policy", None)
        if isinstance(policy, ContextCardPolicy):
            return policy
        return ContextCardPolicy()

    def _context_schedule(self) -> Any:
        asset = getattr(self.settings, "asset", None)
        return getattr(asset, "schedule", None) if asset is not None else None

    def _event_contexts(self, snapshot: "MarketSnapshot", events) -> dict:
        contexts: dict[int, Any] = {}
        policy = self._context_policy()
        schedule = self._context_schedule()
        for event in events:
            try:
                contexts[id(event)] = build_event_context(
                    snapshot, event, policy=policy, schedule=schedule
                )
            except Exception:
                LOGGER.exception("Context card event context failed; continuing without it")
                contexts[id(event)] = None
        return contexts

    def _safe_context_card(
        self,
        snapshot: "MarketSnapshot",
        event: Any,
        *,
        context: Optional[Any] = None,
        reading: Optional[str],
        direction: Optional[str],
        mode: str,
        model_opinion: Optional[dict] = None,
    ) -> Optional[dict]:
        try:
            return build_context_card(
                snapshot,
                event,
                context=context,
                reading=reading,
                direction=direction,
                mode=mode,
                model_opinion=model_opinion,
                policy=self._context_policy(),
                schedule=self._context_schedule(),
            )
        except Exception:
            LOGGER.exception("Context card build failed; continuing without it")
            return None

    def _record_decisions(
        self,
        state: RuntimeState,
        items: list[dict],
        *,
        selected_key: Optional[Any],
        competition: Mapping[str, Any],
    ) -> None:
        sink = getattr(state, "decision_sink", None)
        if sink is None or not items:
            return
        execution = getattr(self.settings, "execution", None) if self.settings is not None else None
        execution_policy = (
            "signal_only"
            if bool(getattr(execution, "signal_only", False))
            else str(getattr(self.settings, "mode", "paper") or "paper")
        )
        engine_mode = str(getattr(self.calibration, "mode", "manual") or "manual")
        ranked = competition.get("ranked") or []
        rank_by_key = {
            str(entry.get("key")): index + 1
            for index, entry in enumerate(ranked)
        }
        gate = competition.get("gate")
        for item in items:
            key = item.get("key")
            event = item.get("event")
            card = item.get("context_card") if isinstance(item.get("context_card"), Mapping) else {}
            pb = (card or {}).get("playbook_decision")
            if not isinstance(pb, Mapping):
                pb = item.get("playbook_decision") if isinstance(item.get("playbook_decision"), Mapping) else None
            admitted = bool(item.get("admitted"))
            reason = str(item.get("reason") or "")
            selected = selected_key is not None and str(key) == str(selected_key)
            if selected:
                action = "take"
                codes = ["signal_selected"]
                if execution_policy == "signal_only":
                    codes.append("execution_suppressed_signal_only")
                primary = "signal_selected"
                decision_source = (
                    "manual_rubric" if engine_mode == "manual" else "trained_model"
                )
            elif admitted and selected_key is not None:
                action = "skip"
                codes = ["not_selected"]
                primary = "not_selected"
                decision_source = "engine"
            elif admitted and gate in ("signal_conflict", "no_clear_signal"):
                action = "skip"
                codes = [str(gate)]
                primary = str(gate)
                decision_source = "engine"
            elif isinstance(pb, Mapping) and pb.get("decision") == "watch_shadow":
                action = "watch"
                codes = ["watch_status"]
                primary = "watch_status"
                decision_source = "engine"
            else:
                action = "skip"
                vetoes = list((pb or {}).get("vetoes") or ()) if isinstance(pb, Mapping) else []
                codes = reason_codes_from_text(reason, decision="", vetoes=vetoes)
                primary = codes[-1] if codes else "unscored"
                decision_source = "engine"
            probability = item.get("probability")
            if not item.get("calibrated") and isinstance(pb, Mapping):
                if probability is None:
                    probability = pb.get("probability_estimate")
            scores = _scorecard_scores(card, item.get("score"), probability)
            scores["rank_score"] = item.get("rank_score")
            scores["rank_source"] = item.get("rank_source")
            manual_probability = None
            if item.get("calibrated"):
                manual_probability = probability
            elif isinstance(pb, Mapping):
                manual_probability = pb.get("probability_estimate")
            band_id, _admission = probability_admission(
                manual_probability, self._probability_bands
            )
            model_opinion = dict(card.get("model_opinion") or {}) if isinstance(card, Mapping) else {}
            if isinstance(pb, Mapping):
                model_opinion["playbook_probability"] = pb.get("probability_estimate")
                model_opinion["playbook_probability_source"] = pb.get("probability_source")
            trained_opinion = model_opinion.get("trained")
            model_receipt = (
                trained_opinion.get("model_receipt")
                if isinstance(trained_opinion, Mapping)
                else None
            )
            if model_receipt is None and isinstance(item.get("item"), Mapping):
                model_receipt = item["item"].get("model_receipt")
            process = {
                "reason_code_valid": bool(primary),
                "has_context_card": bool(card),
                "playbook_evaluated": bool(pb),
                "clear_winner": bool(competition.get("clear")) if admitted else None,
            }
            try:
                sink(
                    timestamp=float(getattr(event, "timestamp", 0.0) or 0.0),
                    asset=str(getattr(event, "asset", "") or ""),
                    entry_price=float(getattr(event, "price", 0.0) or 0.0),
                    candidate_id=item.get("candidate_id"),
                    event_id=int(getattr(event, "event_id", 0) or 0),
                    reading=item.get("reading"),
                    direction=item.get("direction"),
                    trigger_level=getattr(event, "trigger_level", None),
                    workflow="auto",
                    execution_policy=execution_policy,
                    engine_mode=engine_mode,
                    action=action,
                    reason_codes=codes,
                    primary_reason=primary,
                    scores=scores,
                    probability_band=band_id,
                    manual_probability=manual_probability,
                    playbook=(
                        {
                            "id": pb.get("playbook_id"),
                            "status": pb.get("status"),
                            "confidence": pb.get("confidence"),
                            "decision": pb.get("decision"),
                            "eligible": pb.get("eligible"),
                            "conviction": (pb.get("sizing") or {}).get("conviction"),
                            "band": (pb.get("sizing") or {}).get("band_id"),
                            "admission": (pb.get("sizing") or {}).get("admission"),
                            "band_cap": (pb.get("sizing") or {}).get("band_cap"),
                            "probability_estimate": pb.get("probability_estimate"),
                            "rubric_probability": pb.get("rubric_probability"),
                            "probability_source": pb.get("probability_source"),
                            "risk_expectancy": pb.get("risk_expectancy"),
                            "scorecard": pb.get("scorecard"),
                            "sizing": pb.get("sizing"),
                            "policy": pb.get("policy"),
                            "bands": {
                                "bands_id": (pb.get("policy") or {}).get("bands_id"),
                                "bands_version": (pb.get("policy") or {}).get(
                                    "bands_version"
                                ),
                                "bands_sha256": (pb.get("policy") or {}).get(
                                    "bands_sha256"
                                ),
                            },
                        }
                        if isinstance(pb, Mapping)
                        else {}
                    ),
                    model_opinion=model_opinion,
                    profile=dict(
                        self._manual_profile_meta
                        or self._trained_profile_meta
                        or {}
                    ),
                    policy=dict(pb.get("policy") or {}) if isinstance(pb, Mapping) else {},
                    decision_source=decision_source,
                    operator_note="",
                    process_compliance=process,
                    candidate_rank=rank_by_key.get(str(key)),
                    clear_winner=bool(competition.get("clear")) if admitted else None,
                    signal_conflict=bool(gate == "signal_conflict") if admitted else None,
                    condition=(
                        card.get("condition_risk")
                        if isinstance(card, Mapping)
                        else None
                    ),
                    context_card=card or None,
                    model_receipt=model_receipt,
                )
            except Exception:
                LOGGER.exception("Decision journal write failed; continuing")
                continue

    def _evaluate_playbook(
        self,
        *,
        event: Any,
        reading: str,
        direction: str,
        card: Optional[dict],
        state: RuntimeState,
        probability_override: Optional[float] = None,
        probability_source: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        if self.playbook_matcher is None:
            return None
        candidate = {
            "asset": event.asset,
            "timestamp": float(event.timestamp),
            "entry_price": float(event.price),
            "event_id": int(event.event_id),
            "reading": reading,
            "direction": str(direction).upper(),
            "trigger_level": event.trigger_level,
            "features": dict(event.features or {}),
            "levels": dict(event.levels or {}),
        }
        payout = float(
            getattr(state, "payout_rate", 0.0)
            or getattr(self.calibration, "payout_floor", 0.86)
            or 0.86
        )
        try:
            decision = self.playbook_matcher.evaluate(
                candidate,
                card,
                probability_override=probability_override,
                probability_source=probability_source,
                payout=payout,
            )
        except Exception:
            LOGGER.exception("Playbook matcher failed; recording no decision")
            if self.playbook_matcher.mode == "enforce":
                return {
                    "decision": "matcher_error",
                    "eligible": False,
                    "passed": False,
                    "reason": "matcher_error",
                    "playbook_id": None,
                    "status": None,
                }
            return None
        self.last_playbook_decision = decision
        if isinstance(card, dict):
            card["playbook_decision"] = decision
        return decision

    def _emit_candidates(self, state: RuntimeState, evaluations) -> dict[int, str]:
        """Stream every evaluated candidate to the ledger, rejections included.

        Returns a mapping keyed by ``id(evaluation)`` to the ledger candidate id
        so decision-journal rows can link back to the exact candidate row.
        """
        sink = getattr(state, "candidate_sink", None)
        if sink is None:
            return {}
        candidate_ids: dict[int, str] = {}
        sequence = self._reentry_policy.snapshot()
        for evaluation in evaluations:
            event = evaluation.event
            try:
                pip_size = self.calibration.pip_size(event.asset)
            except (KeyError, ValueError):
                pip_size = 0.0
            evidence = dict(getattr(evaluation, "evidence", None) or {})
            try:
                candidate_id = sink(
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
                    regime=evaluation.regime,
                    reentry_chain=sequence["chain"],
                    sequence=sequence,
                    trigger_level=event.trigger_level,
                    directional_probability=evidence.get("directional_probability"),
                    filter_raw_score=evidence.get("filter_raw_score"),
                    filter_probability=evidence.get("filter_probability"),
                    model_features=evidence.get("model_features"),
                    v5_features=evidence.get("v5_features"),
                    model_receipt=evidence.get("model_receipt"),
                    path_ticks=evidence.get("path_ticks"),
                    path_context=evidence.get("path_context"),
                    context_card=getattr(evaluation, "context_card", None),
                    playbook_decision=(
                        (getattr(evaluation, "context_card", None) or {}).get(
                            "playbook_decision"
                        )
                        if isinstance(getattr(evaluation, "context_card", None), dict)
                        else None
                    ),
                )
                if candidate_id:
                    candidate_ids[id(evaluation)] = str(candidate_id)
            except Exception:
                # Ledger failures must never affect trading.
                continue
        return candidate_ids

    def _generate_package_signal(
        self,
        events: list,
        snapshot: "MarketSnapshot",
        state: RuntimeState,
    ) -> Optional[Signal]:
        engine = self._package_engine
        if engine is None:
            return None
        self._condition_controller.roll(
            float(getattr(snapshot, "event_timestamp", 0.0) or 0.0)
        )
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
        payout = float(getattr(state, "payout_rate", 0.0) or 0.0)
        if payout <= 0.0:
            payout = float(engine.payout_rate)
        cooldown = float(getattr(self.calibration, "signal_cooldown_seconds", 60.0))
        admission = getattr(self.calibration, "trained_admission", None)
        admission = dict(admission) if isinstance(admission, Mapping) else {}
        min_probability = admission.get("min_probability")
        min_expected_value = admission.get("min_expected_value")
        package_threshold = float(engine.filter_threshold)
        effective_threshold = package_threshold
        if min_probability is not None:
            effective_threshold = max(
                effective_threshold, float(min_probability)
            )
        tier_name = getattr(self.calibration, "trained_tier", None)
        tier_profile_id = getattr(self.calibration, "trained_profile_id", None)
        candidate_policy = str(
            getattr(engine, "candidate_policy", CANDIDATE_POLICY_FULL)
        )
        is_v5 = bool(getattr(engine, "is_v5", False))
        open_busy = bool(getattr(state, "active_trade", None))
        shadow_busy = self._shadow_position is not None
        contexts = self._event_contexts(snapshot, events)
        card_by_item: dict[int, Any] = {}
        candidates = []
        for event in events:
            poc_3 = float(event.levels["poc_3"])
            path_info = path_context_from_source(
                snapshot.source,
                float(event.timestamp),
                levels=event.levels,
            )
            for reading in candidate_readings(
                event.event_id,
                candidate_policy,
                include_event2_continuation=bool(
                    getattr(engine, "supports_event2_continuation", False)
                ),
            ):
                direction = candidate_direction(
                    reading,
                    event.event_direction,
                    float(event.price),
                    poc_3,
                )
                if direction == 0:
                    continue
                direction_label = "CALL" if direction > 0 else "PUT"
                key = (int(event.event_id), str(event.trigger_level))
                now = float(event.timestamp)
                last = self._recent.get(key)
                cooling = last is not None and (now - last) < cooldown
                if is_v5:
                    try:
                        initial_card = self._safe_context_card(
                            snapshot,
                            event,
                            context=contexts.get(id(event)),
                            reading=reading,
                            direction=direction_label,
                            mode="trained",
                            model_opinion=None,
                        )
                        if initial_card is None:
                            raise ValueError("context card unavailable")
                        v5_features = build_v5_features(
                            event=event,
                            reading=reading,
                            direction=direction_label,
                            card=initial_card,
                            repo_root=getattr(self.settings, "repo_root", None),
                        )
                        prediction = engine.predict_direction(
                            v5_features,
                            state.asset,
                            event=event,
                            event_id=int(event.event_id),
                            event_direction=int(event.event_direction),
                            trigger_level=str(event.trigger_level),
                            reading=reading,
                            side=direction,
                        )
                        raw_score = engine.predict_filter(
                            v5_features,
                            asset=state.asset,
                            side=direction,
                            up_score=prediction.up_score,
                            margin=prediction.margin,
                            readiness="core",
                        )
                        probability = float(engine.calibrate_filter(raw_score))
                        model_receipt = engine.model_receipt(
                            probability=probability,
                            directional_probability=prediction.up_score,
                            filter_raw_score=raw_score,
                            threshold=float(effective_threshold),
                        )
                        if model_receipt is not None and (
                            tier_name or tier_profile_id or admission
                        ):
                            model_receipt["package_threshold"] = round(
                                float(package_threshold), 6
                            )
                            if tier_name:
                                model_receipt["tier"] = tier_name
                            if tier_profile_id:
                                model_receipt["tier_profile_id"] = tier_profile_id
                            if admission:
                                model_receipt["admission"] = dict(admission)
                        filter_features = dict(v5_features)
                    except (ValueError, InsufficientFeatureData) as exc:
                        self._bump(state, "abstain:features_unavailable")
                        self.last_rejection = {
                            "gate": "features_unavailable",
                            "reason": str(exc),
                        }
                        continue
                else:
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
                        prediction = engine.predict_direction(
                            filter_result.features,
                            state.asset,
                            event=event,
                            reading=reading,
                            side=direction,
                        )
                        raw_score = engine.predict_filter(
                            filter_result.features,
                            asset=state.asset,
                            side=direction,
                            up_score=prediction.up_score,
                            margin=prediction.margin,
                            readiness=filter_result.readiness,
                        )
                        probability = float(engine.calibrate_filter(raw_score))
                        filter_features = dict(filter_result.features)
                        model_receipt = None
                    except (ValueError, InsufficientFeatureData) as exc:
                        self._bump(state, "abstain:features_unavailable")
                        self.last_rejection = {
                            "gate": "features_unavailable",
                            "reason": str(exc),
                        }
                        continue
                expected_value = probability * (1.0 + payout) - 1.0
                threshold = effective_threshold
                threshold_ok = probability >= threshold
                expected_value_ok = (
                    min_expected_value is None
                    or expected_value + 1e-6 >= float(min_expected_value)
                )
                passed = (not cooling) and threshold_ok and expected_value_ok
                candidates.append(
                    {
                        "event": event,
                        "direction": direction,
                        "reading": reading,
                        "prediction": prediction,
                        "filter_result": (
                            None if is_v5 else filter_result
                        ),
                        "v5_features": v5_features if is_v5 else None,
                        "model_receipt": model_receipt if is_v5 else None,
                        "raw_score": float(raw_score),
                        "probability": probability,
                        "expected_value": float(expected_value),
                        "threshold": threshold,
                        "package_threshold": package_threshold,
                        "payout": payout,
                        "cooling": bool(cooling),
                        "key": key,
                        "passed": bool(passed),
                        "path_info": path_info,
                    }
                )
        if not candidates:
            self.last_rejection = {
                "gate": "trained_no_decision",
                "reason": "No valid trained candidate",
            }
            return None

        policy = self._reentry_policy
        shadow_mode = bool(policy.enabled and policy.shadow_active)
        for item in candidates:
            if not item["passed"]:
                item["action"] = "skip"
                item["chain_failure"] = None
                continue
            if open_busy or (policy.enabled and shadow_busy):
                item["action"] = "skip_open"
                item["chain_failure"] = None
                continue
            if shadow_mode:
                item["action"] = "shadow"
                item["chain_failure"] = None
                continue
            if policy.enabled:
                failure = policy.check_candidate(
                    side=int(item["direction"]),
                    event_id=int(item["event"].event_id),
                    trigger_level=str(item["event"].trigger_level),
                    probability=float(item["probability"]),
                    raw_score=float(item["raw_score"]),
                )
                if failure is not None:
                    item["action"] = "skip_reentry"
                    item["chain_failure"] = failure
                    continue
            item["action"] = "place"
            item["chain_failure"] = None

        level = _martingale_level(state)
        evaluations = []
        for item in candidates:
            if item["action"] == "place":
                reason = "passed"
            elif item["action"] == "shadow":
                reason = "shadow_probation"
                self._bump(state, "abstain:shadow_probation")
            elif item["action"] == "skip_reentry":
                reason = f"reentry_chain_{item['chain_failure']}"
                self._bump(state, "abstain:reentry_chain")
            elif item["action"] == "skip_open":
                reason = "open_trade"
                self._bump(state, "abstain:open_trade")
            elif item["cooling"]:
                reason = "cooldown"
            else:
                reason = "below_threshold"
            decision = None
            if item["action"] == "place":
                decision = EventDecision(
                    event_id=int(item["event"].event_id),
                    reading=item["reading"],
                    direction=int(item["direction"]),
                    score=float(item["probability"]),
                    probability=float(item["probability"]),
                    calibrated=True,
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
            path_info = item.get("path_info") or {}
            direction_label = "CALL" if int(item["direction"]) > 0 else "PUT"
            trained_opinion = {
                "mode": "trained",
                "directional_probability": float(
                    item["prediction"].up_score
                ),
                "filter_raw_score": float(item["raw_score"]),
                "filter_probability": float(item["probability"]),
                "filter_threshold": float(item["threshold"]),
                "package_filter_threshold": float(package_threshold),
                "expected_value": float(item["expected_value"]),
                "payout_rate": float(payout),
                "admitted": item["action"] == "place",
                "reason": reason,
                "cooling": bool(item["cooling"]),
                "chain_failure": item.get("chain_failure"),
                "package_version": engine.version,
                "candidate_policy": candidate_policy,
            }
            if tier_name:
                trained_opinion["trained_tier"] = tier_name
            if tier_profile_id:
                trained_opinion["trained_profile_id"] = tier_profile_id
            if admission:
                trained_opinion["trained_admission"] = dict(admission)
            if is_v5:
                trained_opinion.update(
                    {
                        "model_generation": "v5",
                        "feature_schema_version": str(
                            getattr(engine, "feature_schema_version", "")
                        ),
                        "model_receipt": item.get("model_receipt"),
                    }
                )
            card = self._safe_context_card(
                snapshot,
                item["event"],
                context=contexts.get(id(item["event"])),
                reading=item["reading"],
                direction=direction_label,
                mode="trained",
                model_opinion={
                    "trained": trained_opinion
                },
            )
            card_by_item[id(item)] = card
            condition_result = self._condition_controller.evaluate(
                card or {},
                probability=float(item["probability"]),
                expected_value=float(item["expected_value"]),
                score=float(item["probability"]),
            )
            condition_action = str(condition_result.get("action") or "allow")
            condition_policy = (
                condition_result.get("policy")
                if isinstance(condition_result.get("policy"), Mapping)
                else {}
            )
            condition_key = str(condition_result.get("key") or "default")
            condition_waiting = bool(condition_result.get("waiting"))
            condition_record = condition_result.get("record")
            if isinstance(card, dict) and condition_record is not None:
                card["condition_risk"] = condition_record
            if condition_waiting:
                self._condition_controller.schedule_shadow(
                    key=condition_key,
                    event=item["event"],
                    direction=int(item["direction"]),
                )
            condition_failures = list(condition_result.get("failures") or [])
            if item["action"] == "place" and condition_failures:
                item["action"] = "skip_condition"
                reason = str(condition_failures[0])
                item["reason"] = reason
                decision = None
                if "condition_cautious" in condition_failures:
                    self._bump(state, "abstain:condition_cautious")
                else:
                    self._bump(state, "abstain:condition_wait")
                if isinstance(card, dict):
                    trained_opinion = (card.get("model_opinion") or {}).get("trained")
                    if isinstance(trained_opinion, dict):
                        trained_opinion["admitted"] = False
                        trained_opinion["reason"] = reason
            elif (
                item["action"] == "place"
                and condition_action == "cautious"
                and not condition_waiting
            ):
                multiplier = max(
                    0.0, float(condition_policy.get("cooldown_multiplier", 1.0) or 1.0)
                )
                now = float(item["event"].timestamp)
                last = self._recent.get(item["key"])
                if last is not None and now - float(last) < cooldown * multiplier:
                    item["action"] = "skip_condition"
                    reason = "condition_cautious"
                    item["reason"] = reason
                    decision = None
                    self._bump(state, "abstain:condition_cautious")
                    if isinstance(card, dict):
                        trained_opinion = (card.get("model_opinion") or {}).get(
                            "trained"
                        )
                        if isinstance(trained_opinion, dict):
                            trained_opinion["admitted"] = False
                            trained_opinion["reason"] = reason
            context_gate = getattr(self.calibration, "context_card_gate", None)
            if (
                context_gate is not None
                and getattr(context_gate, "enabled", False)
                and item["action"] == "place"
            ):
                gate_failures = (
                    ["context_veto:context_card_unavailable"]
                    if card is None
                    else list(context_gate.evaluate(card))
                )
                if gate_failures:
                    item["action"] = "skip_context"
                    reason = ";".join(gate_failures)
                    decision = None
                    self._bump(state, "abstain:context_card")
                    if isinstance(card, dict):
                        card["context_gate_failures"] = gate_failures
                        trained_opinion = (card.get("model_opinion") or {}).get("trained")
                        if isinstance(trained_opinion, dict):
                            trained_opinion["admitted"] = False
                            trained_opinion["reason"] = reason
            playbook_decision = None
            if card is not None and self.playbook_matcher is not None:
                playbook_decision = self._evaluate_playbook(
                    event=item["event"],
                    reading=item["reading"],
                    direction=direction_label,
                    card=card,
                    state=state,
                    probability_override=float(item["probability"]),
                    probability_source="trained_model",
                )
                if isinstance(playbook_decision, Mapping):
                    train_band_id, train_admission = probability_admission(
                        float(item["probability"]), self._probability_bands
                    )
                    self._override_playbook_band(
                        playbook_decision,
                        train_band_id,
                        train_admission,
                        probability=float(item["probability"]),
                    )
                if (
                    self.playbook_matcher.mode == "enforce"
                    and item["action"] == "place"
                    and playbook_decision is not None
                    and not playbook_decision.get("eligible")
                ):
                    item["action"] = "skip_playbook"
                    reason = f"playbook_{playbook_decision.get('decision')}"
                    decision = None
                    self._bump(state, "abstain:playbook")
                    trained_opinion = (card.get("model_opinion") or {}).get("trained")
                    if isinstance(trained_opinion, dict):
                        trained_opinion["admitted"] = False
                        trained_opinion["reason"] = reason
            evaluations.append(
                CandidateEvaluation(
                    event=item["event"],
                    reading=item["reading"],
                    direction=int(item["direction"]),
                    score=float(item["probability"]),
                    probability=float(item["probability"]),
                    calibrated=True,
                    admitted=item["action"] == "place",
                    reason=reason,
                    evidence={
                        "directional_probability": float(
                            item["prediction"].up_score
                        ),
                        "filter_raw_score": float(item["raw_score"]),
                        "filter_probability": float(item["probability"]),
                        "model_features": (
                            dict(item["v5_features"])
                            if is_v5
                            else dict(item["filter_result"].features)
                        ),
                        "v5_features": (
                            dict(item["v5_features"]) if is_v5 else None
                        ),
                        "model_receipt": item.get("model_receipt"),
                        "path_ticks": list(path_info.get("path_ticks") or []),
                        "path_context": dict(path_info.get("path_context") or {}),
                    },
                    decision=decision,
                    level=level,
                    min_score=float(item["threshold"]),
                    regime=None,
                    context_card=card,
                )
            )
        candidate_ids = self._emit_candidates(state, evaluations)
        for item, evaluation in zip(candidates, evaluations):
            item["candidate_id"] = candidate_ids.get(id(evaluation))

        competition_items: list[dict] = []
        use_scorecard_rank = (
            self.playbook_matcher is not None
            and self.playbook_matcher.mode == "enforce"
        )
        for item in candidates:
            card = card_by_item.get(id(item)) or {}
            rank_score, rank_source, _ = _rank_from_card(
                card,
                item["probability"],
                item["probability"],
                use_scorecard=use_scorecard_rank,
            )
            direction = "CALL" if int(item["direction"]) > 0 else "PUT"
            event = item["event"]
            stable_key = (
                f"{event.asset}|{float(event.timestamp):.6f}|"
                f"{int(event.event_id)}|{item['reading']}|{direction}|"
                f"{event.trigger_level}"
            )
            competition_items.append(
                {
                    "key": stable_key,
                    "candidate_id": item.get("candidate_id"),
                    "item": item,
                    "event": item["event"],
                    "reading": item["reading"],
                    "direction": direction,
                    "score": item["probability"],
                    "probability": item["probability"],
                    "calibrated": True,
                    "admitted": item["action"] == "place",
                    "reason": (
                        "passed"
                        if item["action"] == "place"
                        else "shadow_probation"
                        if item["action"] == "shadow"
                        else "open_trade"
                        if item["action"] == "skip_open"
                        else item.get("reason")
                        if item["action"] == "skip_condition"
                        else "cooldown"
                        if item.get("cooling")
                        else item.get("reason")
                        if item["action"] in ("skip_context", "skip_playbook")
                        else "below_threshold"
                    ),
                    "context_card": card,
                    "rank_score": rank_score,
                    "rank_source": rank_source,
                }
            )
        ranked_competition_items = sorted(
            competition_items,
            key=lambda item: (-float(item.get("rank_score", 0.0)), str(item.get("key"))),
        )
        admitted_items = [item for item in competition_items if item["admitted"]]
        # Shadow/off playbook modes must not change order selection: they
        # keep the same probability ranking the engine would use without the
        # playbook. Only enforce mode lets the scorecard rank candidates.
        competition_enabled = bool(admitted_items) and (
            (self.playbook_matcher is not None and self.playbook_matcher.mode == "enforce")
            or getattr(state, "decision_sink", None) is not None
        )
        if competition_enabled:
            competition = _select_clear_winner(admitted_items)
        else:
            raw_admitted = [
                item for item in candidates if item["action"] == "place"
            ]
            legacy_best = max(
                raw_admitted,
                key=lambda item: (
                    item["expected_value"],
                    item["probability"],
                    item["prediction"].margin,
                ),
                default=None,
            )
            winner_entry = next(
                (
                    entry
                    for entry in competition_items
                    if entry["item"] is legacy_best
                ),
                None,
            ) if legacy_best is not None else None
            competition = {
                "clear": winner_entry is not None,
                "winner": winner_entry,
                "ranked": ranked_competition_items,
                "gate": None,
                "gap": None,
            }
        if admitted_items and not competition["clear"]:
            gate = str(competition["gate"] or "no_clear_signal")
            self._bump(state, f"abstain:{gate}")
            self.last_rejection = {
                "gate": gate,
                "reason": (
                    "Signal conflict: competing candidates conflict and no clear winner exists"
                    if gate == "signal_conflict"
                    else "No clear winning signal; staying out"
                ),
            }
            self._record_decisions(
                state,
                competition_items,
                selected_key=None,
                competition=competition,
            )
            return None
        best = competition["winner"]["item"] if competition["clear"] else None
        if best is None:
            shadow_candidates = [
                item for item in candidates if item["action"] == "shadow"
            ]
            if shadow_candidates:
                chosen = max(
                    shadow_candidates,
                    key=lambda item: (
                        item["expected_value"],
                        item["probability"],
                        item["prediction"].margin,
                    ),
                )
                timestamp = float(chosen["event"].timestamp)
                self._recent[chosen["key"]] = timestamp
                self._shadow_position = {
                    "entry_price": float(chosen["event"].price),
                    "side": int(chosen["direction"]),
                    "expiry": timestamp + EVENT_EXPIRY_SECONDS,
                    "event_id": int(chosen["event"].event_id),
                    "trigger_level": str(chosen["event"].trigger_level),
                }
                self._bump(state, "shadow:entered")
                self.last_rejection = {
                    "gate": "shadow_probation",
                    "reason": "Waiting for a winning shadow confirmation trade",
                }
                self._record_decisions(
                    state,
                    competition_items,
                    selected_key=None,
                    competition=competition,
                )
                return None
            if open_busy:
                self.last_rejection = {
                    "gate": "open_trade",
                    "reason": "A trade is already open",
                }
            elif policy.enabled and shadow_busy:
                self.last_rejection = {
                    "gate": "shadow_probation",
                    "reason": "Shadow confirmation trade is still open",
                }
            elif any(item["action"] == "skip_condition" for item in candidates):
                condition_reasons = [
                    str(item.get("reason") or "condition_wait")
                    for item in candidates
                    if item["action"] == "skip_condition"
                ]
                if any("condition_cautious" in text for text in condition_reasons):
                    self._bump(state, "abstain:condition_cautious")
                else:
                    self._bump(state, "abstain:condition_wait")
                self.last_rejection = {
                    "gate": "condition_risk",
                    "reason": "Candidates paused or tightened by the condition risk envelope",
                }
            elif any(item["action"] == "skip_context" for item in candidates):
                self._bump(state, "abstain:context_card")
                self.last_rejection = {
                    "gate": "context_card",
                    "reason": "Candidates rejected by the context card gate",
                }
            elif any(item["action"] == "skip_playbook" for item in candidates):
                self._bump(state, "abstain:playbook")
                self.last_rejection = {
                    "gate": "playbook",
                    "reason": "Candidates rejected by the playbook matcher gate",
                }
            elif any(item["action"] == "skip_reentry" for item in candidates):
                self._bump(state, "abstain:reentry_chain")
                self.last_rejection = {
                    "gate": "reentry_chain",
                    "reason": "Candidates skipped by the re-entry chain",
                }
            elif all(item["cooling"] for item in candidates):
                self._bump(state, "abstain:cooldown")
                self.last_rejection = {
                    "gate": "cooldown",
                    "reason": "Candidate suppressed by the signal cooldown",
                }
            else:
                self._bump(state, "abstain:below_threshold")
                self.last_rejection = {
                    "gate": "below_threshold",
                    "reason": "No candidate cleared the calibrated EV threshold",
                }
            self._record_decisions(
                state,
                competition_items,
                selected_key=None,
                competition=competition,
            )
            return None

        self._record_decisions(
            state,
            competition_items,
            selected_key=competition["winner"].get("key"),
            competition=competition,
        )
        self._recent[best["key"]] = float(best["event"].timestamp)
        event = best["event"]
        probability = float(best["probability"])
        self._bump(state, f"selected:{event.event_id}")
        self._bump(state, "selected")
        self.last_rejection = None
        return self._build_signal(
            event=event,
            reading=best["reading"],
            direction="CALL" if best["direction"] > 0 else "PUT",
            confidence=max(0.01, min(0.99, probability)),
            calibrated=True,
            probability=probability,
            expiry=EVENT_EXPIRY_SECONDS,
            snapshot=snapshot,
            mode="trained",
            decision_details={
                "directional_win_probability": float(
                    best["prediction"].up_score
                ),
                "filter_raw_score": best["raw_score"],
                "filter_calibrated_probability": probability,
                "filter_threshold": best["threshold"],
                "package_filter_threshold": package_threshold,
                "expected_value": best["expected_value"],
                "payout_rate": payout,
                "package_version": engine.version,
                "candidate_id": best.get("candidate_id"),
                "candidate_policy": candidate_policy,
                **(
                    {
                        "model_generation": "v5",
                        "feature_schema_version": str(
                            getattr(engine, "feature_schema_version", "")
                        ),
                        "model_receipt": best.get("model_receipt"),
                        "v5_features": best.get("v5_features"),
                    }
                    if is_v5
                    else {}
                ),
                "reentry_chain": policy.chain,
                "reentry_sequence_before": policy.snapshot(),
                "trained_package": True,
                **(
                    {"trained_tier": tier_name} if tier_name else {}
                ),
                **(
                    {"trained_profile_id": tier_profile_id}
                    if tier_profile_id
                    else {}
                ),
                **(
                    {"trained_admission": dict(admission)} if admission else {}
                ),
                "live_override": bool(live_override_active),
                "live_override_reason": (
                    self.calibration.live_override_reason
                    if live_override_active
                    else None
                ),
                **(
                    {"context_card": card_by_item.get(id(best))}
                    if card_by_item.get(id(best)) is not None
                    else {}
                ),
                **(
                    {
                        "condition": (
                            card_by_item.get(id(best)) or {}
                        ).get("condition_risk")
                    }
                    if (card_by_item.get(id(best)) or {}).get("condition_risk")
                    is not None
                    else {}
                ),
                **(
                    {
                        "playbook_decision": (
                            card_by_item.get(id(best)) or {}
                        ).get("playbook_decision")
                    }
                    if (card_by_item.get(id(best)) or {}).get("playbook_decision")
                    is not None
                    else {}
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
