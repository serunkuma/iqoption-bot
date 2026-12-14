"""Build the configured signal lane.

Exactly one engine runs per process. The lane owns the calibration, the
optional trained package, and the trigger instance; the runtime owns the data
engine and state. Switching ``settings.signal.engine`` is the only lane switch,
and the two engines never stack.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from engines.signal.calibration import Calibration, resolve_calibration
from engines.signal.packages import TrainedPackageInfo, resolve_trained_package

from settings import Settings, SettingsError

ENGINES = ("event_driven", "cycle_driven")


@dataclass(frozen=True)
class SignalLane:
    engine: str
    calibration: Calibration
    trigger: Any
    package: Optional[TrainedPackageInfo]

    @property
    def mode(self) -> str:
        return str(getattr(self.calibration, "mode", ""))

    @property
    def feature_schema_version(self) -> str:
        if self.engine == "event_driven":
            from engines.signal.event_driven.feature_schema import (
                FEATURE_SCHEMA_VERSION,
            )

            return FEATURE_SCHEMA_VERSION
        from engines.signal.cycle_driven.features import FEATURE_SCHEMA_VERSION

        return FEATURE_SCHEMA_VERSION


def build_lane(settings: Settings) -> SignalLane:
    if settings.signal.engine not in ENGINES:
        raise SettingsError(
            f"signal.engine must be one of {ENGINES}; got {settings.signal.engine!r}"
        )
    calibration = resolve_calibration(settings)
    package = resolve_trained_package(settings, calibration)
    _validate_payout(settings, calibration)
    trigger = _build_trigger(settings, calibration)
    return SignalLane(
        engine=settings.signal.engine,
        calibration=calibration,
        trigger=trigger,
        package=package,
    )


def _build_trigger(settings: Settings, calibration: Calibration) -> Any:
    if settings.signal.engine == "event_driven":
        from engines.signal.event_driven.trigger import TriggerEngine

        return TriggerEngine(settings=settings, calibration=calibration)
    from engines.signal.cycle_driven.trigger import TriggerEngine

    return TriggerEngine(settings=settings, calibration=calibration)


def _validate_payout(settings: Settings, calibration: Calibration) -> None:
    floor = getattr(calibration, "payout_floor", None)
    payout = settings.execution.payout
    if floor is None or payout is None:
        return
    if float(payout) + 1e-9 < float(floor):
        raise SettingsError(
            f"execution.payout {float(payout):.4f} is below the "
            f"{settings.signal.engine} payout floor {float(floor):.4f}; "
            "every candidate would abstain"
        )
