"""Build the configured signal lane.

Exactly one engine runs per process. The lane owns the calibration, the
optional trained package, and the trigger instance; the runtime owns the data
engine and state. Switching ``settings.signal.engine`` is the only lane switch,
and the two engines never stack.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional

from engines.signal.calibration import Calibration, resolve_calibration
from engines.signal.packages import TrainedPackageInfo, resolve_trained_package

from settings import Settings, SettingsError

ENGINES = ("event_driven", "cycle_driven", "price_v4", "signal_v6")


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
        if self.engine == "price_v4":
            from engines.signal.event_driven.playbook_v4 import (
                PRICE_FEATURE_SCHEMA_VERSION,
            )

            return PRICE_FEATURE_SCHEMA_VERSION
        if self.engine == "signal_v6":
            schema = str(getattr(self.calibration, "feature_schema_version", "") or "")
            if schema:
                return schema
            from engines.signal.event_driven.playbook_v4 import (
                PRICE_FEATURE_SCHEMA_VERSION,
            )

            return PRICE_FEATURE_SCHEMA_VERSION
        from engines.signal.cycle_driven.features import FEATURE_SCHEMA_VERSION

        return FEATURE_SCHEMA_VERSION


def build_lane(settings: Settings) -> SignalLane:
    if settings.signal.engine not in ENGINES:
        raise SettingsError(
            f"signal.engine must be one of {ENGINES}; got {settings.signal.engine!r}"
        )
    calibration = resolve_calibration(settings)
    if settings.signal.engine in ("price_v4", "signal_v6"):
        package = None
        _validate_payout(settings, calibration)
        trigger = _build_trigger(settings, calibration)
        return SignalLane(
            engine=settings.signal.engine,
            calibration=calibration,
            trigger=trigger,
            package=package,
        )
    package = resolve_trained_package(settings, calibration)
    _validate_payout(settings, calibration)
    _validate_trained_tier(settings, calibration, package)
    trigger = _build_trigger(settings, calibration)
    return SignalLane(
        engine=settings.signal.engine,
        calibration=calibration,
        trigger=trigger,
        package=package,
    )


def _build_trigger(settings: Settings, calibration: Calibration) -> Any:
    if settings.signal.engine == "signal_v6":
        from engines.signal.v6.engine import SignalEngineV6

        try:
            return SignalEngineV6(settings=settings, calibration=calibration)
        except ValueError as exc:
            raise SettingsError(str(exc)) from exc
    if settings.signal.engine == "price_v4":
        from engines.signal.price_v4 import PriceV4Trigger

        try:
            return PriceV4Trigger(settings=settings, calibration=calibration)
        except ValueError as exc:
            raise SettingsError(str(exc)) from exc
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


def _validate_trained_tier(
    settings: Settings,
    calibration: Calibration,
    package: Optional[TrainedPackageInfo],
) -> None:
    if getattr(settings.signal, "mode", "") != "trained":
        return
    tier = getattr(calibration, "trained_tier", None)
    admission = getattr(calibration, "trained_admission", None)
    if tier is None and not admission:
        return
    if package is None:
        raise SettingsError("trained tier profile requires a trained package")
    admission = dict(admission) if isinstance(admission, Mapping) else {}
    min_probability = admission.get("min_probability")
    if min_probability is not None:
        payout = package.payout_rate
        if payout is None:
            payout = settings.execution.payout
        if payout is not None and float(payout) > 0:
            breakeven = 1.0 / (1.0 + float(payout))
            if float(min_probability) + 1e-6 < breakeven:
                raise SettingsError(
                    f"trained tier {tier or 'profile'!r} admission "
                    f"min_probability {float(min_probability):.6f} is below "
                    f"the package payout break-even {breakeven:.6f}"
                )
