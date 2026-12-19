"""Runtime calibration metadata for the shared Signal Engine v6."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional, Tuple

from engines.signal.event_driven.v6_labels import EXPIRY_SECONDS

from .contracts import SIGNAL_V6_ENGINE, SIGNAL_V6_MODES


@dataclass(frozen=True)
class SignalV6Calibration:
    """Static calibration for one signal_v6 lane.

    The playbook bundle is required in both modes. A native v6 trained package
    is also required in ``trained`` mode.
    """

    mode: str = "manual"
    bundle_dir: str = ""
    bundle_id: str = ""
    bundle_schema_version: str = ""
    evidence_status: str = ""
    production_ready: bool = False
    payout_floor: float = 0.84
    signal_valid_for_seconds: int = 8
    signal_cooldown_seconds: float = 300.0
    allow_watch_families: bool = False
    enabled_families: Tuple[str, ...] = ()
    disabled_families: Tuple[str, ...] = ()
    #: Explicit owner-authorized live pilot (bypasses evidence gates only
    #: for the account names configured in the signal set).
    live_pilot: bool = False
    min_tick_sizes: Mapping[str, float] = field(default_factory=dict)
    pip_sizes: Mapping[str, float] = field(default_factory=dict)
    sources: Tuple[str, ...] = ()
    profile_id: Optional[str] = None
    trained_package_path: Optional[str] = None
    trained_package_id: Optional[str] = None
    trained_package_schema_version: Optional[str] = None
    trained_package_evidence_status: Optional[str] = None
    trained_package_production_ready: bool = False
    trained_package_promotion_scope: Optional[str] = None
    feature_schema_version: str = ""
    package_sha256: Optional[str] = None

    def __post_init__(self) -> None:
        if self.mode not in SIGNAL_V6_MODES:
            raise ValueError(
                f"signal_v6 calibration mode must be one of {SIGNAL_V6_MODES}; got {self.mode!r}"
            )
        if not self.bundle_dir:
            raise ValueError("signal_v6 calibration requires bundle_dir")
        if not (0.0 < float(self.payout_floor) < 1.0):
            raise ValueError("signal_v6 payout_floor must be in (0, 1)")
        if not (1 <= int(self.signal_valid_for_seconds) <= int(EXPIRY_SECONDS)):
            raise ValueError("signal_v6 signal_valid_for_seconds must be within expiry")
        if self.mode == "trained" and not self.trained_package_path:
            raise ValueError("signal_v6 trained mode requires a trained package path")

    @property
    def engine(self) -> str:
        return SIGNAL_V6_ENGINE

    def min_tick_size(self, asset: str) -> float:
        try:
            value = float(self.min_tick_sizes[asset])
        except KeyError as exc:
            raise ValueError(f"no min_tick_size configured for {asset!r}") from exc
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"min_tick_size for {asset!r} must be positive")
        return value

    def pip_size(self, asset: str) -> float:
        try:
            value = float(self.pip_sizes[asset])
        except KeyError as exc:
            raise ValueError(f"no pip_size configured for {asset!r}") from exc
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"pip_size for {asset!r} must be positive")
        return value

    def to_dict(self) -> Dict[str, Any]:
        return {
            "engine": SIGNAL_V6_ENGINE,
            "mode": self.mode,
            "bundle_dir": self.bundle_dir,
            "bundle_id": self.bundle_id,
            "bundle_schema_version": self.bundle_schema_version,
            "evidence_status": self.evidence_status,
            "production_ready": self.production_ready,
            "payout_floor": self.payout_floor,
            "signal_valid_for_seconds": self.signal_valid_for_seconds,
            "signal_cooldown_seconds": self.signal_cooldown_seconds,
            "allow_watch_families": self.allow_watch_families,
            "enabled_families": list(self.enabled_families),
            "disabled_families": list(self.disabled_families),
            "live_pilot": self.live_pilot,
            "min_tick_sizes": dict(self.min_tick_sizes),
            "pip_sizes": dict(self.pip_sizes),
            "sources": list(self.sources),
            "profile_id": self.profile_id,
            "trained_package_path": self.trained_package_path,
            "trained_package_id": self.trained_package_id,
            "trained_package_schema_version": self.trained_package_schema_version,
            "trained_package_evidence_status": self.trained_package_evidence_status,
            "trained_package_production_ready": self.trained_package_production_ready,
            "trained_package_promotion_scope": self.trained_package_promotion_scope,
            "feature_schema_version": self.feature_schema_version,
            "package_sha256": self.package_sha256,
        }


__all__ = ["SignalV6Calibration"]
