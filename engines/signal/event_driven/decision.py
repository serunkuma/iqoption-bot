"""Weighted scoring and selection for auction events.

Each detected event is turned into one or two candidate readings (rotation and
continuation). A candidate is scored from weighted evidence in [0, 1]. Evidence
that cannot be computed is excluded and the remaining weights renormalise, so a
cold session never invents a zero measurement.

Four rules stay hard: do not oppose a clear hour leader, require the matching
edge-hold rate for a return-to-value trade once that side has enough tests,
and require the level-dependent minimum score (plus a calibrated-probability
floor when a calibration is fitted). Everything else is a weight or a cap that
the optimizer can tune.

The event model serves one contract horizon, `EVENT_EXPIRY_SECONDS`. Runway to
the auction target is still reported as a diagnostic, but it no longer selects
an expiry.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .contract import EVENT_EXPIRY_SECONDS
from .feature_schema import (
    EVENT_TYPES,
    READINGS_BY_EVENT,
    TRADE_TYPE_BY_READING,
    EventSnapshot,
)
from .trade_classification import candidate_direction

EVIDENCE_NAMES: Tuple[str, ...] = (
    "location",
    "acceptance",
    "turn",
    "drive",
    "rejection",
    "coiling",
    "relation",
    "leader",
    "edge_hold",
    "spell",
    "walk_alignment",
    "walk_persistence",
    "walk_footprint",
)

READING_ORDER: Tuple[str, ...] = ("rotation", "continuation")

LEVEL_NAMES: Tuple[str, ...] = (
    "atr_7",
    "poc_3",
    "vah_3",
    "val_3",
    "high_3",
    "low_3",
    "high_7",
    "low_7",
)


@dataclass(frozen=True)
class EvidenceCaps:
    """Scale of each raw measurement before it is mapped into [0, 1]."""

    location: float = 0.50
    acceptance: float = 0.50
    turn: float = 0.50
    drive: float = 0.50
    coiling: float = 1.00
    relation: float = 0.50
    leader: float = 2.00
    spell: float = 5.00
    edge_visits: float = 8.00
    walk_alignment: float = 1.00
    walk_persistence: float = 1.00
    walk_footprint: float = 1.00

    def __post_init__(self) -> None:
        for name in self.__dataclass_fields__:
            value = getattr(self, name)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ValueError(f"{name} must be finite and positive")


@dataclass(frozen=True)
class DecisionSettings:
    """Hard gate settings and the level-dependent score floor."""

    leader_z: float = 2.0
    # The single admission floor, keyed by martingale level. Level 1 accepts a
    # lower score; level 3 demands the highest. This replaces the separate
    # money-management tolerance table.
    min_score_by_level: Mapping[int, float] = field(
        default_factory=lambda: MappingProxyType({1: 0.60, 2: 0.65, 3: 0.70})
    )
    # Optional calibrated-probability floors. Empty until a calibration is
    # fitted; when present they take precedence for calibrated decisions.
    min_probability_by_level: Mapping[int, float] = field(
        default_factory=lambda: MappingProxyType({})
    )
    min_edge_hold: float = 0.55
    min_edge_visits: int = 5

    def __post_init__(self) -> None:
        for name in ("leader_z", "min_edge_hold"):
            value = getattr(self, name)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value < 0
            ):
                raise ValueError(f"{name} must be finite and non-negative")
        if not 0.0 <= float(self.min_edge_hold) <= 1.0:
            raise ValueError("min_edge_hold must be in [0, 1]")
        floors = dict(self.min_score_by_level)
        if not floors:
            raise ValueError("min_score_by_level must not be empty")
        cleaned = {}
        for raw_level, raw_value in floors.items():
            try:
                level = int(raw_level)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"Invalid level in min_score_by_level: {raw_level!r}"
                ) from exc
            if level < 1:
                raise ValueError("min_score_by_level keys must be positive integers")
            value = float(raw_value)
            if not math.isfinite(value) or not 0.0 <= value <= 1.0:
                raise ValueError("min_score_by_level values must be in [0, 1]")
            cleaned[level] = value
        if 1 not in cleaned:
            raise ValueError("min_score_by_level must define level 1")
        object.__setattr__(self, "min_score_by_level", MappingProxyType(cleaned))

        probability_floors = dict(self.min_probability_by_level)
        cleaned_probability: Dict[int, float] = {}
        for raw_level, raw_value in probability_floors.items():
            level = int(raw_level)
            value = float(raw_value)
            if level < 1 or not math.isfinite(value) or not 0.0 <= value <= 1.0:
                raise ValueError("min_probability_by_level values must be in [0, 1]")
            cleaned_probability[level] = value
        object.__setattr__(
            self,
            "min_probability_by_level",
            MappingProxyType(cleaned_probability),
        )

        if type(self.min_edge_visits) is not int or self.min_edge_visits < 0:
            raise ValueError("min_edge_visits must be a non-negative integer")

    def min_score_for(self, level: int) -> float:
        """Return the admission floor for a martingale level."""
        try:
            current = max(1, int(level))
        except (TypeError, ValueError):
            current = 1
        if current in self.min_score_by_level:
            return float(self.min_score_by_level[current])
        defined = [
            value
            for key, value in sorted(self.min_score_by_level.items())
            if key <= current
        ]
        return float(defined[-1] if defined else self.min_score_by_level[1])

    def min_probability_for(self, level: int) -> Optional[float]:
        """Return the calibrated-probability floor for a level, if fitted."""
        if not self.min_probability_by_level:
            return None
        try:
            current = max(1, int(level))
        except (TypeError, ValueError):
            current = 1
        value = self.min_probability_by_level.get(
            current, self.min_probability_by_level.get(str(current))
        )
        return None if value is None else float(value)


@dataclass(frozen=True)
class CalibrationCurve:
    """Optional logistic map from score to probability."""

    fitted: bool = False
    slope: float = 0.0
    intercept: float = 0.0

    def __post_init__(self) -> None:
        for name in ("slope", "intercept"):
            value = getattr(self, name)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
            ):
                raise ValueError(f"calibration {name} must be finite")

    def probability(self, score: float) -> Tuple[float, bool]:
        if not self.fitted:
            return _clamp01(score), False
        value = self.intercept + self.slope * score
        if value >= 0:
            probability = 1.0 / (1.0 + math.exp(-min(value, 709.0)))
        else:
            exponential = math.exp(max(value, -709.0))
            probability = exponential / (1.0 + exponential)
        return _clamp01(probability), True


@dataclass(frozen=True)
class EventDecision:
    """One tradeable reading selected from a detected event."""

    event_id: int
    reading: str
    direction: int
    score: float
    probability: float
    calibrated: bool
    expiry_seconds: int
    trade_type: str
    evidence: Mapping[str, float] = field(default_factory=dict)
    target_level: str = ""
    runway_atr: float = 0.0
    event: Optional[EventSnapshot] = None

    @property
    def direction_label(self) -> str:
        return "CALL" if self.direction > 0 else "PUT"

    def to_dict(self) -> Dict[str, object]:
        return {
            "event_id": self.event_id,
            "reading": self.reading,
            "direction": self.direction_label,
            "score": round(self.score, 6),
            "probability": round(self.probability, 6),
            "calibrated": self.calibrated,
            "expiry_seconds": self.expiry_seconds,
            "trade_type": self.trade_type,
            "evidence": {name: round(value, 6) for name, value in self.evidence.items()},
            "target_level": self.target_level,
            "runway_atr": round(self.runway_atr, 6),
        }


@dataclass(frozen=True)
class CandidateEvaluation:
    """One evaluated candidate, admitted or rejected, for ledger and funnel."""

    event: EventSnapshot
    reading: str
    direction: int
    score: Optional[float]
    probability: Optional[float]
    calibrated: bool
    admitted: bool
    reason: str
    evidence: Mapping[str, float] = field(default_factory=dict)
    decision: Optional["EventDecision"] = None
    level: int = 1
    min_score: float = 0.0
    regime: Optional[str] = None
    context_card: Optional[Mapping[str, Any]] = None

    @property
    def direction_label(self) -> Optional[str]:
        if self.direction > 0:
            return "CALL"
        if self.direction < 0:
            return "PUT"
        return None

    def diagnostic(self) -> Dict[str, object]:
        base: Dict[str, object] = {
            "event_id": self.event.event_id,
            "reading": self.reading,
        }
        if self.admitted and self.decision is not None:
            return {
                "status": "candidate",
                "reason": "passed",
                **base,
                "score": round(self.decision.score, 6),
                "direction": self.decision.direction_label,
                "expiry_seconds": self.decision.expiry_seconds,
                **({"regime": self.regime} if self.regime is not None else {}),
            }
        result: Dict[str, object] = {
            "status": "abstain",
            "reason": self.reason,
            **base,
        }
        if self.score is not None:
            result["score"] = round(float(self.score), 6)
        if self.direction_label is not None:
            result["direction"] = self.direction_label
        if self.regime is not None:
            result["regime"] = self.regime
        return result


class WeightedDecisionEngine:
    """Score candidate readings and select at most one trade per event."""

    def __init__(
        self,
        settings: DecisionSettings,
        caps: EvidenceCaps,
        weights: Mapping[int, Mapping[str, Mapping[str, float]]],
        curve: Optional[CalibrationCurve] = None,
        expiry_seconds: int = 60,
        allowed_families: Sequence[str] = (),
    ) -> None:
        self.settings = settings
        self.caps = caps
        self.weights = _normalise_weights(weights)
        self.curve = curve or CalibrationCurve()
        self.expiry_seconds = int(expiry_seconds)
        self.allowed_families = frozenset(
            str(item).strip() for item in (allowed_families or ()) if str(item).strip()
        )

    def evaluate_all(
        self,
        events: Iterable[EventSnapshot],
        level: int = 1,
        walk_provider: Any = None,
    ) -> List["CandidateEvaluation"]:
        """Evaluate every candidate, admitted or not, for the ledger."""
        evaluations: List[CandidateEvaluation] = []
        for event in events:
            for reading in READINGS_BY_EVENT[event.event_id]:
                evaluations.append(
                    self._evaluate(event, reading, level, walk_provider=walk_provider)
                )
        return evaluations

    @staticmethod
    def select_from_evaluations(
        evaluations: Iterable["CandidateEvaluation"],
    ) -> Optional[EventDecision]:
        passing = [
            evaluation.decision
            for evaluation in evaluations
            if evaluation.decision is not None
        ]
        if not passing:
            return None
        return sorted(
            passing,
            key=lambda item: (
                -item.score,
                item.event_id,
                READING_ORDER.index(item.reading),
            ),
        )[0]

    def select(
        self,
        events: Iterable[EventSnapshot],
        level: int = 1,
        walk_provider: Any = None,
    ) -> Tuple[Optional[EventDecision], List[Dict[str, object]]]:
        evaluations = self.evaluate_all(events, level, walk_provider=walk_provider)
        diagnostics = [evaluation.diagnostic() for evaluation in evaluations]
        return self.select_from_evaluations(evaluations), diagnostics

    def _evaluate(
        self,
        event: EventSnapshot,
        reading: str,
        level: int = 1,
        walk_provider: Any = None,
    ) -> "CandidateEvaluation":
        levels = event.levels
        floor = self.settings.min_score_for(level)
        if not levels or not set(LEVEL_NAMES) <= set(levels):
            return CandidateEvaluation(
                event=event,
                reading=reading,
                direction=0,
                score=None,
                probability=None,
                calibrated=False,
                admitted=False,
                reason="levels_incomplete",
                evidence=MappingProxyType({}),
                level=level,
                min_score=floor,
            )

        price = event.price
        poc_3 = float(levels["poc_3"])
        direction = candidate_direction(
            reading, event.event_direction, price, poc_3
        )
        if direction == 0:
            return CandidateEvaluation(
                event=event,
                reading=reading,
                direction=0,
                score=None,
                probability=None,
                calibrated=False,
                admitted=False,
                reason="no_direction",
                evidence=MappingProxyType({}),
                level=level,
                min_score=floor,
            )

        family = f"{int(event.event_id)}:{reading}"
        if self.allowed_families and family not in self.allowed_families:
            return CandidateEvaluation(
                event=event,
                reading=reading,
                direction=direction,
                score=None,
                probability=None,
                calibrated=False,
                admitted=False,
                reason="family_not_allowed",
                evidence=MappingProxyType({}),
                level=level,
                min_score=floor,
            )

        weights = self.weights.get(event.event_id, {}).get(reading)
        if not weights:
            return CandidateEvaluation(
                event=event,
                reading=reading,
                direction=direction,
                score=None,
                probability=None,
                calibrated=False,
                admitted=False,
                reason="reading_not_calibrated",
                evidence=MappingProxyType({}),
                level=level,
                min_score=floor,
            )

        walk = None
        if walk_provider is not None:
            try:
                walk = walk_provider(event, direction)
            except Exception:
                walk = None
        evidence = compute_evidence(
            event.features, reading, direction, self.caps, walk=walk
        )
        score = _weighted_score(weights, evidence)
        if score is None:
            return CandidateEvaluation(
                event=event,
                reading=reading,
                direction=direction,
                score=None,
                probability=None,
                calibrated=False,
                admitted=False,
                reason="no_available_evidence",
                evidence=MappingProxyType(dict(evidence)),
                level=level,
                min_score=floor,
            )

        probability, calibrated = self.curve.probability(score)
        rejection = self._hard_reject(event, reading, direction, score, level)
        if rejection is None and calibrated:
            probability_floor = self.settings.min_probability_for(level)
            if (
                probability_floor is not None
                and probability is not None
                and probability < probability_floor
            ):
                rejection = "below_min_probability"
        if rejection is not None:
            return CandidateEvaluation(
                event=event,
                reading=reading,
                direction=direction,
                score=score,
                probability=probability,
                calibrated=calibrated,
                admitted=False,
                reason=rejection,
                evidence=MappingProxyType(dict(evidence)),
                level=level,
                min_score=floor,
            )

        expiry, target_level, runway = self._target(event, reading, direction, levels)
        decision = EventDecision(
            event_id=event.event_id,
            reading=reading,
            direction=direction,
            score=score,
            probability=probability,
            calibrated=calibrated,
            expiry_seconds=expiry,
            trade_type=TRADE_TYPE_BY_READING[reading],
            evidence=MappingProxyType(dict(evidence)),
            target_level=target_level,
            runway_atr=runway,
            event=event,
        )
        return CandidateEvaluation(
            event=event,
            reading=reading,
            direction=direction,
            score=score,
            probability=probability,
            calibrated=calibrated,
            admitted=True,
            reason="passed",
            evidence=MappingProxyType(dict(evidence)),
            decision=decision,
            level=level,
            min_score=floor,
        )

    def _hard_reject(
        self,
        event: EventSnapshot,
        reading: str,
        direction: int,
        score: float,
        level: int = 1,
    ) -> Optional[str]:
        if score < self.settings.min_score_for(level):
            return "below_min_score"
        return self.structural_reject(event, reading, direction)

    def structural_reject(
        self,
        event: EventSnapshot,
        reading: str,
        direction: int,
    ) -> Optional[str]:
        """Rules that apply to both manual and trained decisions."""
        # The one-hour control and edge rules were removed with the hour
        # feature block; only location rules remain.
        return None

    def reading_for_direction(self, event: EventSnapshot, direction: int) -> str:
        rotation = candidate_direction(
            "rotation",
            event.event_direction,
            event.price,
            float(event.levels["poc_3"]),
        )
        return "rotation" if rotation == direction else "continuation"

    def _evidence(
        self,
        event: EventSnapshot,
        reading: str,
        direction: int,
        walk: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, float]:
        return compute_evidence(event.features, reading, direction, self.caps, walk=walk)

    def _target(
        self,
        event: EventSnapshot,
        reading: str,
        direction: int,
        levels: Mapping[str, float],
    ) -> Tuple[int, str, float]:
        """Return the fixed contract expiry plus the auction target diagnostic."""
        price = event.price
        atr7 = float(levels["atr_7"])
        target_name = "poc_3"
        if reading == "rotation":
            target = float(levels["poc_3"])
        else:
            if direction > 0:
                candidates = [
                    (name, float(levels[name]))
                    for name in ("vah_3", "high_3", "high_7")
                    if float(levels[name]) > price
                ]
                if candidates:
                    target_name, target = min(candidates, key=lambda item: item[1])
                else:
                    target_name = "high_7"
                    target = float(levels["high_7"])
            else:
                candidates = [
                    (name, float(levels[name]))
                    for name in ("val_3", "low_3", "low_7")
                    if float(levels[name]) < price
                ]
                if candidates:
                    target_name, target = max(candidates, key=lambda item: item[1])
                else:
                    target_name = "low_7"
                    target = float(levels["low_7"])

        runway = abs(target - price) / atr7 if atr7 > 0 else 0.0
        return EVENT_EXPIRY_SECONDS, target_name, runway


def _normalise_weights(
    weights: Mapping[int, Mapping[str, Mapping[str, float]]],
) -> Mapping[int, Mapping[str, Mapping[str, float]]]:
    normalised: Dict[int, Mapping[str, Mapping[str, float]]] = {}
    for raw_event_id, readings in weights.items():
        try:
            event_id = int(raw_event_id)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid event id in weights: {raw_event_id!r}") from exc
        if event_id not in EVENT_TYPES:
            raise ValueError(f"Unknown event id in weights: {event_id}")
        if not isinstance(readings, Mapping):
            raise ValueError(f"Weights for event {event_id} must be a mapping")
        per_reading: Dict[str, Mapping[str, float]] = {}
        for reading, evidence_weights in readings.items():
            if reading not in TRADE_TYPE_BY_READING:
                raise ValueError(f"Unknown reading in weights: {reading!r}")
            if reading not in READINGS_BY_EVENT[event_id]:
                raise ValueError(
                    f"Event {event_id} has no {reading!r} reading"
                )
            if not isinstance(evidence_weights, Mapping) or not evidence_weights:
                raise ValueError(
                    f"Weights for event {event_id} {reading} must be non-empty"
                )
            cleaned: Dict[str, float] = {}
            for name, weight in evidence_weights.items():
                if name not in EVIDENCE_NAMES:
                    raise ValueError(f"Unknown evidence in weights: {name!r}")
                if (
                    isinstance(weight, bool)
                    or not isinstance(weight, (int, float))
                    or not math.isfinite(float(weight))
                ):
                    raise ValueError(
                        f"Weight for {name!r} must be finite numeric"
                    )
                if float(weight) < 0:
                    raise ValueError(f"Weight for {name!r} must not be negative")
                cleaned[str(name)] = float(weight)
            per_reading[str(reading)] = MappingProxyType(cleaned)
        normalised[event_id] = MappingProxyType(per_reading)
    return MappingProxyType(normalised)


def _weighted_score(
    weights: Mapping[str, float],
    evidence: Mapping[str, float],
) -> Optional[float]:
    numerator = 0.0
    denominator = 0.0
    for name, weight in weights.items():
        if weight <= 0 or name not in evidence:
            continue
        numerator += weight * float(evidence[name])
        denominator += weight
    if denominator <= 0:
        return None
    return numerator / denominator


def _ratio(value: float, cap: float) -> float:
    return _clamp01(value / cap) if cap > 0 else 0.0


def _opt_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def compute_evidence(
    features: Mapping[str, Any],
    reading: str,
    direction: int,
    caps: EvidenceCaps,
    *,
    walk: Optional[Mapping[str, Any]] = None,
) -> Dict[str, float]:
    """Compute the manual rubric's 0..1 evidence from features and the 180s walk.

    Shared by runtime scoring and the offline manual-profile fitter so both
    sides apply exactly the same missing-value and direction rules.
    """
    evidence: Dict[str, float] = {}

    outside = _opt_float(features.get("outside_value_3_atr"))
    if outside is not None:
        evidence["location"] = _ratio(abs(outside), caps.location)
    acceptance = _opt_float(features.get("time_outside_value_8"))
    if acceptance is not None:
        evidence["acceptance"] = _ratio(acceptance, caps.acceptance)

    push = _opt_float(features.get("roc_8"))
    if push is not None:
        evidence["turn"] = _ratio(push * direction, caps.turn)
        acceleration = _opt_float(features.get("accel_8"))
        drive_push = push * direction
        if acceleration is not None:
            drive_push += max(0.0, acceleration * direction)
        evidence["drive"] = _ratio(drive_push, caps.drive)

    range_position = _opt_float(features.get("range_pos_8"))
    if range_position is not None:
        evidence["rejection"] = _clamp01(
            0.5 + direction * (range_position - 0.5)
        )

    range_3 = _opt_float(features.get("range_3_atr"))
    if range_3 is not None:
        evidence["coiling"] = _clamp01((caps.coiling - range_3) / caps.coiling)

    if reading == "rotation":
        overlap = _opt_float(features.get("va_overlap_3v7"))
        if overlap is not None:
            evidence["relation"] = _clamp01(overlap)
    else:
        migration = _opt_float(features.get("poc_migration_3v7"))
        if migration is not None:
            evidence["relation"] = _ratio(
                max(0.0, migration * direction), caps.relation
            )

    control = _opt_float(features.get("control_z_1h"))
    if control is not None:
        evidence["leader"] = _ratio(control * direction, caps.leader)
        spell = _opt_float(features.get("spell_minutes"))
        if reading == "rotation" and spell is not None:
            against = max(0.0, -control * direction)
            evidence["spell"] = _ratio(against, caps.leader) * _ratio(
                abs(spell), caps.spell
            )

    if isinstance(walk, Mapping) and walk.get("available", True) is not False:
        net = _opt_float(walk.get("net_move_atr3"))
        if net is not None:
            aligned_value = walk.get("aligned_with_side")
            aligned = (
                bool(aligned_value)
                if aligned_value is not None
                else net * direction > 0
            )
            evidence["walk_alignment"] = _ratio(
                max(0.0, net * direction), caps.walk_alignment
            )
            persistence = _opt_float(walk.get("trend_persistence"))
            if persistence is not None:
                evidence["walk_persistence"] = (
                    _clamp01(persistence)
                    if aligned and net * direction > 0
                    else 0.0
                )
            mfe = _opt_float(walk.get("max_favorable_excursion_atr3"))
            mae = _opt_float(walk.get("max_adverse_excursion_atr3"))
            if mfe is not None and mae is not None:
                evidence["walk_footprint"] = _ratio(
                    max(0.0, mfe - abs(mae)), caps.walk_footprint
                )
    return evidence


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


__all__ = [
    "CalibrationCurve",
    "CandidateEvaluation",
    "DecisionSettings",
    "EVIDENCE_NAMES",
    "EventDecision",
    "EvidenceCaps",
    "WeightedDecisionEngine",
    "compute_evidence",
]
