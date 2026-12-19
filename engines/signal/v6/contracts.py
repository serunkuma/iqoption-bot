"""Contracts and version identifiers for Signal Engine v6."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

SIGNAL_V6_ENGINE = "signal_v6"
SIGNAL_V6_MODES: Tuple[str, ...] = ("manual", "trained")

#: Native v6 trained package schema/format. Kept distinct from the legacy
#: v5 trained package schema 8 and from playbook bundle schemas.
TRAINED_PACKAGE_SCHEMA_VERSION = "9.0.0"
TRAINED_PACKAGE_FORMAT = "signal_v6_trained"
TRAINED_FEATURE_SCHEMA_VERSION = "signal_v6_trained.1.0.0"

#: Fixed 60-second Blitz contract.
EXPIRY_SECONDS = 60.0
BAR_SECONDS = 5.0
MIN_BARS = 73
MAX_BARS = 600


@dataclass(frozen=True)
class PlaybookBundleIdentity:
    bundle_dir: str
    bundle_id: str
    schema_version: str
    evidence_status: str
    production_ready: bool
    files: Mapping[str, str] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "bundle_dir": self.bundle_dir,
            "bundle_id": self.bundle_id,
            "schema_version": self.schema_version,
            "evidence_status": self.evidence_status,
            "production_ready": self.production_ready,
            "files": dict(self.files),
        }


@dataclass(frozen=True)
class CandidateContext:
    asset: str
    family_id: str
    side: str
    signal_timestamp: float
    bar_timestamp: float
    features: Mapping[str, Optional[float]]
    playbook: Mapping[str, Any]
    state: Mapping[str, Any]


@dataclass(frozen=True)
class DecisionV6:
    admission: str
    reasons: Tuple[str, ...]
    family_id: str
    asset: str
    side: str
    probability: Optional[float]
    expected_value: Optional[float]
    band_id: Optional[str]
    band_cap: Optional[float]
    playbook: Mapping[str, Any]
    model: Optional[Mapping[str, Any]] = None


__all__ = [
    "BAR_SECONDS",
    "CandidateContext",
    "DecisionV6",
    "EXPIRY_SECONDS",
    "MAX_BARS",
    "MIN_BARS",
    "PlaybookBundleIdentity",
    "SIGNAL_V6_ENGINE",
    "SIGNAL_V6_MODES",
    "TRAINED_FEATURE_SCHEMA_VERSION",
    "TRAINED_PACKAGE_FORMAT",
    "TRAINED_PACKAGE_SCHEMA_VERSION",
]
