"""Resolve the calibration overlay for the configured signal engine.

Two engines exist, and exactly one is active per run:

- ``event_driven``: an event stream plus a weighted decision (manual) or a
  trained package (trained).
- ``cycle_driven``: a streak condition, a seven-candle cycle, and a measured or
  bar-close entry (rule), optionally plus a trained package.

Signal configurations come from the account's named signal set in
``settings.json``. Trained sets inline their package manifests; manual sets
pin one full static profile per asset symbol. Asset tick sizes live on the
lanes and override the calibration fallback maps.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Union

from engines.risk.condition import load_risk_profile
from engines.signal.cycle_driven.calibration import CycleDrivenCalibration
from engines.signal.price_v4 import (
    PRICE_V4_ENGINE,
    PRICE_V4_MODE,
    PriceV4Calibration,
)
from engines.signal.v6.calibration import SignalV6Calibration
from engines.signal.v6.contracts import SIGNAL_V6_ENGINE, SIGNAL_V6_MODES
from engines.signal.event_driven.calibration import (
    DEFAULT_CALIBRATION_PATH,
    EventDrivenCalibration,
)

from settings import Settings, SettingsError, SignalSettings

Calibration = Union[
    EventDrivenCalibration,
    CycleDrivenCalibration,
    PriceV4Calibration,
    SignalV6Calibration,
]


def resolve_calibration(settings: Settings) -> Calibration:
    if settings.signal.engine == SIGNAL_V6_ENGINE:
        return _resolve_signal_v6(settings)
    if settings.signal.engine == PRICE_V4_ENGINE:
        return _resolve_price_v4(settings)
    if settings.signal.engine == "event_driven":
        return _resolve_event(settings)
    return _resolve_cycle(settings)


def _resolve_signal_v6(settings: Settings) -> SignalV6Calibration:
    signal = settings.signal
    mode = str(getattr(signal, "mode", "manual") or "manual").strip().lower()
    if mode not in SIGNAL_V6_MODES:
        raise SettingsError(
            f"signal_v6 mode must be one of {SIGNAL_V6_MODES}; got {mode!r}"
        )
    if signal.playbook_bundle is None:
        raise SettingsError(
            f"signal_v6 signal set {signal.signal_set!r} requires playbook_bundle"
        )
    bundle_dir = settings.resolve(signal.playbook_bundle)
    if not bundle_dir.is_dir():
        raise SettingsError(f"signal_v6 bundle directory is missing: {bundle_dir}")
    from engines.signal.event_driven.playbook_v4 import (
        PRICE_FEATURE_SCHEMA_VERSION,
        load_bundle,
        verify_bundle,
    )
    from engines.signal.v6.package import load_v6_trained_package

    verification = verify_bundle(bundle_dir)
    if not verification.get("ok"):
        raise SettingsError(
            f"signal_v6 bundle failed verification at {bundle_dir}: "
            + "; ".join(verification.get("issues") or [])
        )
    bundle = load_bundle(bundle_dir)
    manifest = bundle.get("manifest") or {}
    asset = settings.asset
    min_tick = asset.min_tick_size
    if min_tick is None or float(min_tick) <= 0:
        raise SettingsError(
            f"signal_v6 lane {asset.symbol!r} requires min_tick_size in settings lanes"
        )
    pip = asset.pip_size if asset.pip_size is not None else min_tick
    allow_watch = bool(getattr(signal, "allow_watch_families", False))
    account_kind = str(getattr(settings, "account_kind", "") or "")
    account_name = str(getattr(settings, "account_name", "") or "")
    live_pilot_accounts = {
        str(item) for item in (getattr(signal, "live_pilot_accounts", ()) or ())
    }
    live_pilot = bool(account_name and account_name in live_pilot_accounts)
    if live_pilot and (mode != "trained" or not allow_watch):
        raise SettingsError(
            "signal_v6 live_pilot_accounts requires mode='trained' and "
            "allow_watch_families=true"
        )
    if allow_watch and account_kind != "demo" and not live_pilot:
        raise SettingsError(
            "signal_v6 allow_watch_families is permitted only for demo accounts "
            "or explicitly listed live_pilot_accounts; live accounts require "
            "production_ready evidence"
        )
    bundle_files = {
        str(k): str(v) for k, v in (manifest.get("files") or {}).items()
    }
    sources = tuple(
        str(bundle_dir / name)
        for name in (
            "playbook.json",
            "scorecard.json",
            "bands.json",
            "manifest.json",
            "examples/worked_example.json",
        )
        if (bundle_dir / name).is_file()
    )
    package = None
    package_path = None
    feature_schema_version = PRICE_FEATURE_SCHEMA_VERSION
    if mode == "trained":
        if signal.trained_manifest is None:
            raise SettingsError(
                f"signal_v6 trained lane {asset.symbol!r} requires a package manifest"
            )
        package_path = settings.resolve(signal.trained_manifest)
        try:
            package = load_v6_trained_package(
                package_path, expected_asset=asset.symbol, bundle=bundle
            )
        except (OSError, ValueError) as exc:
            raise SettingsError(
                f"invalid signal_v6 trained package for {asset.symbol}: {exc}"
            ) from exc
        if not set(package.family_ids).intersection(
            {
                str(item.get("family_id") or "")
                for item in (bundle.get("playbook") or {}).get("families") or []
                if str(item.get("asset") or "") == asset.symbol
            }
        ):
            raise SettingsError(
                f"signal_v6 trained package for {asset.symbol} covers no bundle families"
            )
        sources = sources + (str(package_path),)
        feature_schema_version = package.feature_schema_version
        if account_kind != "demo" and not live_pilot:
            if (
                not bool(manifest.get("production_ready"))
                or not package.production_ready
                or package.evidence_status != "holdout_positive"
                or package.promotion_scope != "live"
            ):
                raise SettingsError(
                    "signal_v6 live accounts require production_ready playbook and "
                    "holdout_positive live-scope trained package"
                )
    else:
        if (
            account_kind != "demo"
            and not live_pilot
            and not bool(manifest.get("production_ready"))
        ):
            raise SettingsError(
                "signal_v6 live accounts require a production_ready playbook bundle"
            )
    return SignalV6Calibration(
        mode=mode,
        bundle_dir=str(bundle_dir),
        bundle_id=str(manifest.get("bundle_id") or ""),
        bundle_schema_version=str(manifest.get("schema_version") or ""),
        evidence_status=str(manifest.get("evidence_status") or ""),
        production_ready=bool(manifest.get("production_ready")),
        payout_floor=float(getattr(signal, "payout_floor", 0.84) or 0.84),
        signal_valid_for_seconds=8,
        signal_cooldown_seconds=float(
            getattr(signal, "signal_cooldown_seconds", None) or 300.0
        ),
        allow_watch_families=allow_watch,
        enabled_families=tuple(getattr(signal, "enabled_families", ()) or ()),
        disabled_families=tuple(getattr(signal, "disabled_families", ()) or ()),
        live_pilot=live_pilot,
        min_tick_sizes={asset.symbol: float(min_tick)},
        pip_sizes={asset.symbol: float(pip)},
        sources=sources,
        profile_id=(
            package.package_id
            if package is not None
            else str(manifest.get("bundle_id") or "") or None
        ),
        trained_package_path=str(package_path) if package_path is not None else None,
        trained_package_id=package.package_id if package is not None else None,
        trained_package_schema_version=(
            str(package.payload.get("schema_version"))
            if package is not None
            else None
        ),
        trained_package_evidence_status=(
            package.evidence_status if package is not None else None
        ),
        trained_package_production_ready=(
            bool(package.production_ready) if package is not None else False
        ),
        trained_package_promotion_scope=(
            package.promotion_scope if package is not None else None
        ),
        feature_schema_version=feature_schema_version,
        package_sha256=package.package_sha256 if package is not None else None,
    )


def _resolve_price_v4(settings: Settings) -> PriceV4Calibration:
    signal = settings.signal
    if signal.playbook_bundle is None:
        raise SettingsError(
            f"price_v4 signal set {signal.signal_set!r} requires playbook_bundle"
        )
    bundle_dir = settings.resolve(signal.playbook_bundle)
    if not bundle_dir.is_dir():
        raise SettingsError(f"price_v4 bundle directory is missing: {bundle_dir}")
    from engines.signal.event_driven.playbook_v4 import load_bundle, verify_bundle

    verification = verify_bundle(bundle_dir)
    if not verification.get("ok"):
        raise SettingsError(
            f"price_v4 bundle failed verification at {bundle_dir}: "
            + "; ".join(verification.get("issues") or [])
        )
    bundle = load_bundle(bundle_dir)
    manifest = bundle.get("manifest") or {}
    asset = settings.asset
    min_tick = asset.min_tick_size
    if min_tick is None or float(min_tick) <= 0:
        raise SettingsError(
            f"price_v4 lane {asset.symbol!r} requires min_tick_size in settings lanes"
        )
    pip = asset.pip_size if asset.pip_size is not None else min_tick
    allow_watch = bool(getattr(signal, "allow_watch_families", False))
    if allow_watch and str(getattr(settings, "account_kind", "") or "") != "demo":
        raise SettingsError(
            "price_v4 allow_watch_families is permitted only for demo accounts; "
            "live accounts require production_ready evidence"
        )
    sources = tuple(
        str(bundle_dir / name)
        for name in ("playbook.json", "scorecard.json", "bands.json", "manifest.json")
        if (bundle_dir / name).is_file()
    )
    return PriceV4Calibration(
        mode=PRICE_V4_MODE,
        bundle_dir=str(bundle_dir),
        bundle_id=str(manifest.get("bundle_id") or ""),
        evidence_status=str(manifest.get("evidence_status") or ""),
        production_ready=bool(manifest.get("production_ready")),
        payout_floor=float(getattr(signal, "payout_floor", 0.84) or 0.84),
        signal_valid_for_seconds=8,
        signal_cooldown_seconds=float(
            getattr(signal, "signal_cooldown_seconds", None) or 300.0
        ),
        allow_watch_families=allow_watch,
        enabled_families=tuple(getattr(signal, "enabled_families", ()) or ()),
        disabled_families=tuple(getattr(signal, "disabled_families", ()) or ()),
        min_tick_sizes={asset.symbol: float(min_tick)},
        pip_sizes={asset.symbol: float(pip)},
        sources=sources,
        profile_id=str(manifest.get("bundle_id") or "") or None,
    )


def _resolve_event(settings: Settings) -> EventDrivenCalibration:
    signal = settings.signal
    path = (
        settings.resolve(signal.calibration_path)
        if signal.calibration_path is not None
        else None
    )
    sources: tuple[str, ...] = ()
    if signal.mode == "trained" and path is None and signal.trained_manifest is not None:
        manifest = settings.resolve(signal.trained_manifest)
        calibration = _inline_trained_calibration(signal, manifest)
    elif signal.mode == "manual" and path is not None:
        try:
            calibration = EventDrivenCalibration.load(str(path))
        except (OSError, ValueError) as exc:
            raise SettingsError(
                f"invalid event calibration for {settings.asset.symbol}: {exc}"
            ) from exc
    else:
        if path is None:
            raise SettingsError(
                f"signal set {signal.signal_set!r} has no calibration or "
                "trained package for an event_driven lane"
            )
        if not path.is_file():
            raise SettingsError(f"signal calibration is missing: {path}")
        try:
            calibration = EventDrivenCalibration.load(str(path))
        except (OSError, ValueError) as exc:
            raise SettingsError(f"invalid event calibration {path}: {exc}") from exc
    if calibration.trained_manifest:
        manifest_path = settings.resolve(calibration.trained_manifest)
        calibration = replace(
            calibration,
            trained_manifest=str(manifest_path),
        )
    if signal.risk_profile_path is not None:
        risk_path = settings.resolve(signal.risk_profile_path)
        try:
            risk_payload = load_risk_profile(risk_path)
        except (OSError, ValueError) as exc:
            raise SettingsError(
                f"invalid trained risk profile for {settings.asset.symbol}: {exc}"
            ) from exc
        profile_asset = risk_payload.get("asset")
        if profile_asset not in (None, "", settings.asset.symbol):
            raise SettingsError(
                f"trained risk profile asset {profile_asset!r} does not match "
                f"lane {settings.asset.symbol!r}"
            )
        condition_risk = dict(risk_payload["condition_risk"])
        condition_risk["profile_id"] = risk_payload["profile_id"]
        updates: dict[str, object] = {"condition_risk": condition_risk}
        if risk_payload.get("tier") is not None:
            updates["trained_tier"] = risk_payload["tier"]
        if risk_payload.get("profile_id"):
            updates["trained_profile_id"] = risk_payload["profile_id"]
        admission = dict(risk_payload.get("admission") or {})
        if admission:
            min_probability = admission.get("min_probability")
            if min_probability is not None:
                payout_floor = float(
                    getattr(calibration, "payout_floor", 0.86) or 0.86
                )
                breakeven = 1.0 / (1.0 + payout_floor)
                if float(min_probability) + 1e-6 < breakeven:
                    raise SettingsError(
                        f"trained tier admission min_probability "
                        f"{float(min_probability):.6f} is below the payout "
                        f"break-even {breakeven:.6f} for payout floor "
                        f"{payout_floor:.4f}"
                    )
            updates["trained_admission"] = admission
        cooldown = risk_payload.get("signal_cooldown_seconds")
        if cooldown is not None:
            updates["signal_cooldown_seconds"] = float(cooldown)
        if risk_payload.get("probability_bands"):
            updates["probability_bands"] = tuple(
                dict(band)
                for band in risk_payload["probability_bands"]
            )
            updates["band_derivation"] = dict(
                risk_payload.get("band_derivation") or {}
            )
        calibration = replace(calibration, **updates)
    calibration = _apply_lane_tick_sizes(calibration, settings)
    asset = settings.asset.symbol
    try:
        calibration.min_tick_size(asset)
        calibration.pip_size(asset)
    except ValueError as exc:
        raise SettingsError(f"event calibration for {asset}: {exc}") from exc
    return calibration


def _inline_trained_calibration(
    signal: SignalSettings, manifest: Path
) -> EventDrivenCalibration:
    base = EventDrivenCalibration.load()
    mapping = base.to_mapping()
    mapping["mode"] = "trained"
    mapping["trained_manifest"] = str(manifest)
    mapping["payout_floor"] = float(signal.payout_floor)
    if signal.reentry_chain is not None:
        mapping["reentry_chain"] = signal.reentry_chain
    if signal.signal_cooldown_seconds is not None:
        mapping["signal_cooldown_seconds"] = float(signal.signal_cooldown_seconds)
    mapping.pop("sources", None)
    try:
        return EventDrivenCalibration.from_mapping(mapping, sources=(str(DEFAULT_CALIBRATION_PATH), str(manifest)))
    except ValueError as exc:
        raise SettingsError(
            f"invalid trained signal set {signal.signal_set!r}: {exc}"
        ) from exc


def _apply_lane_tick_sizes(
    calibration: EventDrivenCalibration, settings: Settings
) -> EventDrivenCalibration:
    asset = settings.asset
    min_tick = asset.min_tick_size
    pip = asset.pip_size
    if min_tick is None and pip is None:
        return calibration
    min_sizes = dict(calibration.min_tick_sizes)
    pip_sizes = dict(calibration.pip_sizes)
    if min_tick is not None:
        min_sizes[asset.symbol] = float(min_tick)
    if pip is not None:
        pip_sizes[asset.symbol] = float(pip)
    return replace(calibration, min_tick_sizes=min_sizes, pip_sizes=pip_sizes)


def _resolve_cycle(settings: Settings) -> CycleDrivenCalibration:
    path = calibration_path(settings)
    if not path.is_file():
        raise SettingsError(f"signal calibration is missing: {path}")
    try:
        calibration = CycleDrivenCalibration.load(str(path))
    except (OSError, ValueError) as exc:
        raise SettingsError(f"invalid cycle calibration {path}: {exc}") from exc
    if calibration.mode == "trained":
        if not calibration.model_path:
            raise SettingsError("trained cycle calibration has no model_path")
        calibration = replace(
            calibration,
            model_path=str(settings.resolve(calibration.model_path)),
        )
    return calibration


def calibration_path(settings: Settings) -> Path:
    signal = settings.signal
    if signal.calibration_path is None:
        raise SettingsError(
            f"signal set {signal.signal_set!r} does not define a calibration file"
        )
    return settings.resolve(signal.calibration_path)


def tick_size(calibration: Calibration, asset: str) -> float:
    """Price quantum for either calibration shape."""
    cycle_method = getattr(calibration, "tick_size", None)
    if callable(cycle_method):
        return float(cycle_method(asset))
    return float(calibration.min_tick_size(asset))
