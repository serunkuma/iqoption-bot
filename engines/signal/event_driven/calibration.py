"""Static calibration for the event-driven signal model.

The default file lives beside this module; an instance may override it at
``instances/{name}/event_driven/calibration.json``. Two modes exist: ``manual``
scores candidates from the calibrated weights, ``trained`` loads a pinned
``.joblib`` artifact per asset.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

from engines.risk.condition import (
    validate_condition_risk,
    validate_trained_admission,
    validate_trained_tier,
)

from .context_card import ContextCardPolicy, ManualContextGate
from .decision import (
    CalibrationCurve,
    DecisionSettings,
    EvidenceCaps,
    _normalise_weights,
)
from .contract import EVENT_EXPIRY_SECONDS
from .event_detector import EventDetectorConfig
from .feature_schema import EVENT_TYPES, READINGS_BY_EVENT
from .reentry import CHAIN_NONE, canonical_chain_name
from .scorecard_v2 import (
    PROFILE_CALIBRATION_METHOD,
    validate_profile_band_table,
    validate_profile_calibration,
)

DEFAULT_CALIBRATION_PATH = Path(__file__).with_name("calibration.json")
# The event model serves one contract horizon. This tuple exists so validation
# can report the supported value explicitly.
ALLOWED_EXPIRIES: Tuple[int, ...] = (EVENT_EXPIRY_SECONDS,)
ALLOWED_MODES: Tuple[str, ...] = ("manual", "trained")


@dataclass(frozen=True)
class EventDrivenCalibration:
    mode: str = "manual"
    detector: EventDetectorConfig = field(default_factory=EventDetectorConfig)
    expiry_seconds: int = 60
    signal_valid_for_seconds: int = 8
    signal_cooldown_seconds: float = 60.0
    min_delta_pips: float = 0.0
    decision: DecisionSettings = field(default_factory=DecisionSettings)
    evidence_caps: EvidenceCaps = field(default_factory=EvidenceCaps)
    weights: Mapping[int, Mapping[str, Mapping[str, float]]] = field(
        default_factory=dict
    )
    calibration: CalibrationCurve = field(default_factory=CalibrationCurve)
    #: Profile-local asset calibration block (v2 neutral playbook contract).
    profile_calibration: Mapping[str, Any] = field(default_factory=dict)
    calibrated: bool = False
    min_tick_sizes: Mapping[str, float] = field(default_factory=dict)
    pip_sizes: Mapping[str, float] = field(default_factory=dict)
    payout_floor: float = 0.86
    trained_manifest: Optional[str] = None
    live_override: bool = False
    live_override_reason: Optional[str] = None
    reentry_chain: str = CHAIN_NONE
    context_card_policy: ContextCardPolicy = field(default_factory=ContextCardPolicy)
    context_card_gate: ManualContextGate = field(default_factory=ManualContextGate)
    #: Optional family allowlist (``"{event_id}:{reading}"``); empty means all.
    allowed_families: Tuple[str, ...] = ()
    #: Per-profile, data-derived probability bands; empty uses the global policy.
    probability_bands: Tuple[Mapping[str, Any], ...] = ()
    band_derivation: Mapping[str, Any] = field(default_factory=dict)
    fit_metadata: Mapping[str, Any] = field(default_factory=dict)
    #: Static identity for a pinned manual profile (never switched mid-run).
    profile_id: Optional[str] = None
    #: Static condition-aware risk envelope (allow/cautious/wait per condition).
    condition_risk: Mapping[str, Any] = field(default_factory=dict)
    #: Optional pinned trained tier policy (admission + profile identity).
    trained_tier: Optional[str] = None
    trained_profile_id: Optional[str] = None
    trained_admission: Mapping[str, Any] = field(default_factory=dict)
    sources: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.mode not in ALLOWED_MODES:
            raise ValueError(f"event calibration mode must be one of {ALLOWED_MODES}")
        object.__setattr__(
            self, "reentry_chain", canonical_chain_name(self.reentry_chain)
        )
        if self.expiry_seconds not in ALLOWED_EXPIRIES:
            raise ValueError(
                "event calibration expiry_seconds is fixed at "
                f"{EVENT_EXPIRY_SECONDS}s; got {self.expiry_seconds}"
            )
        if not math.isfinite(float(self.min_delta_pips)) or self.min_delta_pips < 0:
            raise ValueError("event calibration min_delta_pips must be finite and non-negative")
        if (
            not math.isfinite(float(self.payout_floor))
            or not 0.0 < float(self.payout_floor) < 1.0
        ):
            raise ValueError("event calibration payout_floor must be between 0 and 1")
        if not math.isfinite(float(self.signal_cooldown_seconds)) or self.signal_cooldown_seconds < 0:
            raise ValueError("event calibration signal_cooldown_seconds must be finite and non-negative")
        if not 1 <= int(self.signal_valid_for_seconds) <= int(self.expiry_seconds):
            raise ValueError(
                "event calibration signal_valid_for_seconds must be between 1 and expiry"
            )
        if self.profile_calibration:
            object.__setattr__(
                self,
                "profile_calibration",
                validate_profile_calibration(self.profile_calibration),
            )
        if self.mode == "manual" and not self.weights and not self.profile_calibration:
            raise ValueError(
                "manual event calibration requires weights or a profile calibration block"
            )
        cleaned_families: list[str] = []
        for raw_family in self.allowed_families or ():
            family = str(raw_family).strip()
            if ":" not in family:
                raise ValueError(
                    f"event calibration allowed_families entry must be event_id:reading, got {family!r}"
                )
            raw_event, reading = family.split(":", 1)
            try:
                event_id = int(raw_event)
            except ValueError as exc:
                raise ValueError(
                    f"Invalid event id in allowed_families: {family!r}"
                ) from exc
            if event_id not in EVENT_TYPES or reading not in READINGS_BY_EVENT[event_id]:
                raise ValueError(f"Unknown event family: {family!r}")
            cleaned_families.append(f"{event_id}:{reading}")
        object.__setattr__(self, "allowed_families", tuple(dict.fromkeys(cleaned_families)))
        if self.probability_bands and self.profile_calibration:
            object.__setattr__(
                self,
                "probability_bands",
                tuple(
                    validate_profile_band_table(
                        [dict(band) for band in self.probability_bands]
                    )
                ),
            )
        elif self.probability_bands:
            seen_ids: set[str] = set()
            cleaned_bands: list[Dict[str, Any]] = []
            for raw_band in self.probability_bands:
                if not isinstance(raw_band, Mapping):
                    raise ValueError("event calibration probability_bands entries must be objects")
                band_id = str(raw_band.get("id") or "").strip()
                if not band_id or band_id in seen_ids:
                    raise ValueError("event calibration probability band requires a unique id")
                seen_ids.add(band_id)
                try:
                    minimum = float(raw_band.get("min_probability"))
                    cap = float(raw_band.get("cap", 1.0))
                except (TypeError, ValueError) as exc:
                    raise ValueError(
                        f"event calibration band {band_id!r} min_probability/cap must be numeric"
                    ) from exc
                if not math.isfinite(minimum) or not 0.0 <= minimum <= 1.0:
                    raise ValueError(
                        f"event calibration band {band_id!r} min_probability must be 0..1"
                    )
                if not math.isfinite(cap) or cap < 1.0:
                    raise ValueError(
                        f"event calibration band {band_id!r} cap must be >= 1.0"
                    )
                admission = str(raw_band.get("admission") or "").strip().lower()
                if admission not in ("deny", "allow_fixed", "allow"):
                    raise ValueError(
                        f"event calibration band {band_id!r} admission must be deny/allow_fixed/allow"
                    )
                cleaned = dict(raw_band)
                cleaned.update(
                    {
                        "id": band_id,
                        "min_probability": minimum,
                        "cap": cap,
                        "admission": admission,
                    }
                )
                cleaned_bands.append(cleaned)
            cleaned_bands.sort(key=lambda item: item["min_probability"])
            object.__setattr__(self, "probability_bands", tuple(cleaned_bands))
        if not isinstance(self.band_derivation, Mapping):
            raise ValueError("event calibration band_derivation must be a mapping")
        if not isinstance(self.fit_metadata, Mapping):
            raise ValueError("event calibration fit_metadata must be a mapping")
        object.__setattr__(
            self,
            "condition_risk",
            validate_condition_risk(dict(self.condition_risk or {})),
        )
        object.__setattr__(
            self,
            "trained_tier",
            validate_trained_tier(self.trained_tier),
        )
        if self.trained_profile_id is not None:
            profile = str(self.trained_profile_id).strip()
            object.__setattr__(self, "trained_profile_id", profile or None)
        object.__setattr__(
            self,
            "trained_admission",
            validate_trained_admission(dict(self.trained_admission or {})),
        )
        if self.profile_id is not None:
            profile_id = str(self.profile_id).strip()
            object.__setattr__(self, "profile_id", profile_id or None)
        if self.mode == "trained" and not self.trained_manifest:
            raise ValueError("trained event calibration requires trained_manifest")
        if self.live_override and self.mode != "trained":
            raise ValueError("live_override is only valid in trained mode")
        if self.live_override and not str(self.live_override_reason or "").strip():
            raise ValueError("live_override requires a non-empty live_override_reason")
        for name in ("min_tick_sizes", "pip_sizes"):
            values = getattr(self, name)
            if not isinstance(values, Mapping):
                raise ValueError(f"event calibration {name} must be a mapping")
            for asset, value in values.items():
                if (
                    not isinstance(asset, str)
                    or not asset
                    or isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(float(value))
                    or float(value) <= 0
                ):
                    raise ValueError(
                        f"event calibration {name} entries must be finite positive numbers"
                    )

    def min_tick_size(self, asset: str) -> float:
        value = self.min_tick_sizes.get(asset)
        if value is None:
            raise ValueError(
                f"Event-driven calibration must define a min tick size for asset {asset!r}"
            )
        return float(value)

    def pip_size(self, asset: str) -> float:
        value = self.pip_sizes.get(asset)
        if value is None:
            raise ValueError(
                f"Event-driven calibration must define a pip size for asset {asset!r}"
            )
        return float(value)

    def to_mapping(self) -> Dict[str, Any]:
        return {
            "mode": self.mode,
            "expiry_seconds": self.expiry_seconds,
            "signal_valid_for_seconds": self.signal_valid_for_seconds,
            "signal_cooldown_seconds": self.signal_cooldown_seconds,
            "min_delta_pips": self.min_delta_pips,
            "detector": {
                name: getattr(self.detector, name)
                for name in self.detector.__dataclass_fields__
            },
            "decision": {
                "leader_z": self.decision.leader_z,
                "min_score_by_level": {
                    str(level): value
                    for level, value in sorted(self.decision.min_score_by_level.items())
                },
                "min_probability_by_level": {
                    str(level): value
                    for level, value in sorted(
                        self.decision.min_probability_by_level.items()
                    )
                },
                "min_edge_hold": self.decision.min_edge_hold,
                "min_edge_visits": self.decision.min_edge_visits,
            },
            "evidence_caps": {
                name: getattr(self.evidence_caps, name)
                for name in self.evidence_caps.__dataclass_fields__
            },
            "weights": {
                str(event_id): {
                    reading: dict(evidence)
                    for reading, evidence in readings.items()
                }
                for event_id, readings in self.weights.items()
            },
            "calibration": (
                dict(self.profile_calibration)
                if self.profile_calibration
                else {
                    "fitted": self.calibration.fitted,
                    "slope": self.calibration.slope,
                    "intercept": self.calibration.intercept,
                }
            ),
            "min_tick_sizes": dict(self.min_tick_sizes),
            "pip_sizes": dict(self.pip_sizes),
            "payout_floor": self.payout_floor,
            "trained_manifest": self.trained_manifest,
            "live_override": self.live_override,
            "live_override_reason": self.live_override_reason,
            "reentry_chain": self.reentry_chain,
            "context_card": {
                "policy": self.context_card_policy.to_dict(),
                "gate": self.context_card_gate.to_dict(),
            },
            "allowed_families": list(self.allowed_families),
            "probability_bands": [dict(band) for band in self.probability_bands],
            "band_derivation": dict(self.band_derivation),
            "fit_metadata": dict(self.fit_metadata),
            "profile_id": self.profile_id,
            "condition_risk": dict(self.condition_risk),
            "trained_tier": self.trained_tier,
            "trained_profile_id": self.trained_profile_id,
            "trained_admission": dict(self.trained_admission),
        }

    def with_overrides(self, overrides: Mapping[str, Any]) -> "EventDrivenCalibration":
        """Return a copy with nested or dotted optimizer overrides applied."""
        base = self.to_mapping()

        def merge(node: Dict[str, Any], overlay: Mapping[str, Any]) -> None:
            for key, value in overlay.items():
                key_text = str(key)
                if isinstance(value, Mapping):
                    child = node.get(key_text)
                    if key_text == "calibration" and (
                        "probabilities_by_total" in value
                        or value.get("method") == PROFILE_CALIBRATION_METHOD
                    ):
                        node[key_text] = dict(value)
                        continue
                    if not isinstance(child, dict):
                        child = {}
                        node[key_text] = child
                    merge(child, value)
                    continue
                if "." in key_text:
                    parts = key_text.split(".")
                    target = node
                    for part in parts[:-1]:
                        existing = target.get(part)
                        if not isinstance(existing, dict):
                            existing = {}
                            target[part] = existing
                        target = existing
                    target[parts[-1]] = value
                    continue
                node[key_text] = value

        merge(base, overrides)
        return type(self).from_mapping(base, sources=self.sources)

    @classmethod
    def load(
        cls,
        override_path: Optional[str] = None,
        default_path: Optional[Path] = None,
    ) -> "EventDrivenCalibration":
        default_path = default_path or DEFAULT_CALIBRATION_PATH
        override: Optional[Dict[str, Any]] = None
        if override_path and Path(override_path).is_file():
            override = _read_mapping(Path(override_path))
        if override is not None and isinstance(override.get("calibration"), Mapping) and (
            "probabilities_by_total" in override.get("calibration")
            or override["calibration"].get("method") == PROFILE_CALIBRATION_METHOD
        ):
            # A v2 manual profile is a standalone pinned configuration; do not
            # merge legacy rubric weights/caps/curve from the engine defaults.
            return cls.from_mapping(override, sources=(str(override_path),))
        base = _read_mapping(default_path) if default_path.is_file() else {}
        sources = [str(default_path)] if default_path.is_file() else []
        if override is not None:
            base = _merge(base, override)
            sources.append(str(override_path))
        return cls.from_mapping(base, sources=tuple(sources))

    @classmethod
    def from_mapping(
        cls,
        config: Mapping[str, Any],
        sources: Tuple[str, ...] = (),
    ) -> "EventDrivenCalibration":
        known = {
            "mode",
            "expiry_seconds",
            "signal_valid_for_seconds",
            "signal_cooldown_seconds",
            "min_delta_pips",
            "detector",
            "decision",
            "evidence_caps",
            "weights",
            "calibration",
            "profile_calibration",
            "min_tick_sizes",
            "pip_sizes",
            "payout_floor",
            "trained_manifest",
            "live_override",
            "live_override_reason",
            "reentry_chain",
            "context_card",
            "allowed_families",
            "probability_bands",
            "band_derivation",
            "fit_metadata",
            "profile_id",
            "condition_risk",
            "trained_tier",
            "trained_profile_id",
            "trained_admission",
        }
        unknown = set(config) - known
        if unknown:
            raise ValueError(f"Unknown event calibration keys: {sorted(unknown)}")

        detector_raw = config.get("detector", {})
        if not isinstance(detector_raw, Mapping):
            raise ValueError("event calibration detector must be a mapping")
        decision_raw = config.get("decision", {})
        if not isinstance(decision_raw, Mapping):
            raise ValueError("event calibration decision must be a mapping")
        caps_raw = config.get("evidence_caps", {})
        if not isinstance(caps_raw, Mapping):
            raise ValueError("event calibration evidence_caps must be a mapping")
        weights_raw = config.get("weights", {})
        if not isinstance(weights_raw, Mapping):
            raise ValueError("event calibration weights must be a mapping")
        curve_raw = config.get("calibration", {})
        if not isinstance(curve_raw, Mapping):
            raise ValueError("event calibration calibration section must be a mapping")
        profile_calibration_raw: Mapping[str, Any] = {}
        if "profile_calibration" in config and config.get("profile_calibration"):
            explicit = config.get("profile_calibration")
            if not isinstance(explicit, Mapping):
                raise ValueError("event profile_calibration must be a mapping")
            profile_calibration_raw = explicit
        elif (
            "probabilities_by_total" in curve_raw
            or curve_raw.get("method") == PROFILE_CALIBRATION_METHOD
        ):
            profile_calibration_raw = curve_raw
            curve_raw = {}
        context_card_raw = config.get("context_card", {})
        if not isinstance(context_card_raw, Mapping):
            raise ValueError("event calibration context_card section must be a mapping")
        context_card_unknown = set(context_card_raw) - {"policy", "gate"}
        if context_card_unknown:
            raise ValueError(
                "Unknown event context_card keys: "
                f"{sorted(context_card_unknown)}"
            )
        policy_raw = context_card_raw.get("policy", {})
        gate_raw = context_card_raw.get("gate", {})
        if not isinstance(policy_raw, Mapping):
            raise ValueError("event calibration context_card.policy must be a mapping")
        if not isinstance(gate_raw, Mapping):
            raise ValueError("event calibration context_card.gate must be a mapping")
        context_card_policy = ContextCardPolicy.from_mapping(policy_raw)
        context_card_gate = ManualContextGate.from_mapping(gate_raw)
        decision_known = set(DecisionSettings.__dataclass_fields__)
        decision_unknown = set(decision_raw) - decision_known - {"min_score"}
        if decision_unknown:
            raise ValueError(
                f"Unknown event decision settings: {sorted(decision_unknown)}"
            )
        decision_values = dict(decision_raw)
        # Legacy scalar min_score becomes the same floor at every level.
        if "min_score" in decision_values and "min_score_by_level" not in decision_values:
            legacy = float(decision_values.pop("min_score"))
            decision_values["min_score_by_level"] = {1: legacy, 2: legacy, 3: legacy}
        else:
            decision_values.pop("min_score", None)
        floors = decision_values.get("min_score_by_level")
        if isinstance(floors, Mapping):
            decision_values["min_score_by_level"] = {
                int(level): float(value) for level, value in floors.items()
            }
        probability_floors = decision_values.get("min_probability_by_level")
        if isinstance(probability_floors, Mapping):
            decision_values["min_probability_by_level"] = {
                int(level): float(value)
                for level, value in probability_floors.items()
            }
        else:
            decision_values.pop("min_probability_by_level", None)
        caps_known = set(EvidenceCaps.__dataclass_fields__)
        caps_unknown = set(caps_raw) - caps_known
        if caps_unknown:
            raise ValueError(
                f"Unknown event evidence caps: {sorted(caps_unknown)}"
            )

        return cls(
            mode=str(config.get("mode", "manual")),
            detector=EventDetectorConfig.from_mapping(detector_raw),
            expiry_seconds=int(config.get("expiry_seconds", 60)),
            signal_valid_for_seconds=int(config.get("signal_valid_for_seconds", 8)),
            signal_cooldown_seconds=float(config.get("signal_cooldown_seconds", 60.0)),
            min_delta_pips=float(config.get("min_delta_pips", 0.0)),
            decision=DecisionSettings(**decision_values),
            evidence_caps=EvidenceCaps(**dict(caps_raw)),
            weights=_normalise_weights(weights_raw),
            calibration=CalibrationCurve(**dict(curve_raw)),
            profile_calibration=dict(profile_calibration_raw or {}),
            min_tick_sizes=dict(config.get("min_tick_sizes", {})),
            pip_sizes=dict(config.get("pip_sizes", {})),
            payout_floor=float(config.get("payout_floor", 0.86)),
            trained_manifest=(
                str(config["trained_manifest"])
                if config.get("trained_manifest") is not None
                else None
            ),
            live_override=bool(config.get("live_override", False)),
            live_override_reason=(
                str(config["live_override_reason"])
                if config.get("live_override_reason") is not None
                else None
            ),
            reentry_chain=canonical_chain_name(config.get("reentry_chain")),
            context_card_policy=context_card_policy,
            context_card_gate=context_card_gate,
            allowed_families=tuple(
                str(item)
                for item in (config.get("allowed_families") or ())
            ),
            probability_bands=tuple(
                dict(item)
                for item in (config.get("probability_bands") or ())
            ),
            band_derivation=dict(config.get("band_derivation") or {}),
            fit_metadata=dict(config.get("fit_metadata") or {}),
            profile_id=(
                str(config["profile_id"])
                if config.get("profile_id") is not None
                else None
            ),
            condition_risk=dict(config.get("condition_risk") or {}),
            trained_tier=(
                str(config["trained_tier"])
                if config.get("trained_tier") is not None
                else None
            ),
            trained_profile_id=(
                str(config["trained_profile_id"])
                if config.get("trained_profile_id") is not None
                else None
            ),
            trained_admission=dict(config.get("trained_admission") or {}),
            sources=sources,
        )


def _read_mapping(path: Path) -> Dict[str, Any]:
    with path.open("r", encoding="utf-8") as source:
        data = json.load(source)
    if not isinstance(data, Mapping):
        raise ValueError(f"Event calibration must be a JSON object: {path}")
    return dict(data)


def _merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> Dict[str, Any]:
    """Merge an instance override without discarding default entries."""
    merged: Dict[str, Any] = dict(base)
    for key, value in override.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            child = dict(merged[key])
            if key == "calibration" and (
                "probabilities_by_total" in value
                or value.get("method") == PROFILE_CALIBRATION_METHOD
            ):
                # Replace legacy curve fields when switching to a profile
                # calibration block.
                child = dict(value)
            elif key in ("min_tick_sizes", "pip_sizes"):
                child.update(value)
            elif key == "weights":
                for event_id, readings in value.items():
                    if isinstance(readings, Mapping) and isinstance(child.get(str(event_id)), Mapping):
                        event_entry = dict(child[str(event_id)])
                        for reading, evidence in readings.items():
                            if isinstance(evidence, Mapping) and isinstance(event_entry.get(str(reading)), Mapping):
                                merged_evidence = dict(event_entry[str(reading)])
                                merged_evidence.update(evidence)
                                event_entry[str(reading)] = merged_evidence
                            else:
                                event_entry[str(reading)] = evidence
                        child[str(event_id)] = event_entry
                    else:
                        child[event_id] = readings
            else:
                child = _merge(child, value)
            merged[key] = child
        else:
            merged[key] = value
    return merged


__all__ = [
    "ALLOWED_EXPIRIES",
    "ALLOWED_MODES",
    "DEFAULT_CALIBRATION_PATH",
    "EventDrivenCalibration",
]
