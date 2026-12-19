"""Price-only v4 playbook runtime trigger.

This is the live/demo adapter for the frozen v4 price-only playbook and
scorecard. It builds 5-second bars internally from incoming ticks, computes the
same causal price-only features used offline, evaluates asset-specific families
from the hash-verified bundle at each bar close, and emits normal ``Signal``
objects for the existing execution engines.

Safety is explicit:

* bundle hashes and schema are verified before a lane starts;
* production/live evidence is required by default;
* ``allow_watch_families`` is permitted only on demo accounts and is an explicit
  research opt-in for watch families;
* ``enabled_families`` / ``disabled_families`` control which bundle families
  are active without editing the frozen bundle;
* setup, freshness, cooldown, EV bands, and schedule gating stay fail-closed.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from engines.contracts import RuntimeState, Signal, TickData
from engines.signal.quality import normalize_quality

from .event_driven.playbook_v4 import (
    BlitzPolicy,
    PRICE_FEATURE_NAMES,
    PRICE_FEATURE_SCHEMA_VERSION,
    compute_price_features,
    evaluate_v4_candidate,
    load_bundle,
    verify_bundle,
)
from .event_driven.v6_labels import EXPIRY_SECONDS

PRICE_V4_ENGINE = "price_v4"
PRICE_V4_MODE = "v4"
PRICE_V4_MIN_BARS = 73
PRICE_V4_MAX_BARS = 600
PRICE_V4_BAR_SECONDS = 5.0


@dataclass(frozen=True)
class PriceV4Calibration:
    """Runtime calibration metadata for a price_v4 signal set."""

    mode: str = PRICE_V4_MODE
    bundle_dir: str = ""
    bundle_id: str = ""
    evidence_status: str = ""
    production_ready: bool = False
    payout_floor: float = 0.84
    signal_valid_for_seconds: int = 8
    signal_cooldown_seconds: float = 300.0
    allow_watch_families: bool = False
    enabled_families: Tuple[str, ...] = ()
    disabled_families: Tuple[str, ...] = ()
    min_tick_sizes: Mapping[str, float] = field(default_factory=dict)
    pip_sizes: Mapping[str, float] = field(default_factory=dict)
    sources: Tuple[str, ...] = ()
    profile_id: Optional[str] = None

    def __post_init__(self) -> None:
        if self.mode != PRICE_V4_MODE:
            raise ValueError(f"price_v4 calibration mode must be {PRICE_V4_MODE!r}")
        if not self.bundle_dir:
            raise ValueError("price_v4 calibration requires bundle_dir")
        if not (0.0 < float(self.payout_floor) < 1.0):
            raise ValueError("price_v4 payout_floor must be in (0, 1)")
        if not (1 <= int(self.signal_valid_for_seconds) <= int(EXPIRY_SECONDS)):
            raise ValueError("price_v4 signal_valid_for_seconds must be within expiry")
        if self.allow_watch_families and self.evidence_status == "holdout_positive":
            # Fine: a validated bundle may still opt into watch families; no error.
            pass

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
            "mode": self.mode,
            "bundle_dir": self.bundle_dir,
            "bundle_id": self.bundle_id,
            "evidence_status": self.evidence_status,
            "production_ready": self.production_ready,
            "payout_floor": self.payout_floor,
            "signal_valid_for_seconds": self.signal_valid_for_seconds,
            "signal_cooldown_seconds": self.signal_cooldown_seconds,
            "allow_watch_families": self.allow_watch_families,
            "enabled_families": list(self.enabled_families),
            "disabled_families": list(self.disabled_families),
            "min_tick_sizes": dict(self.min_tick_sizes),
            "pip_sizes": dict(self.pip_sizes),
            "sources": list(self.sources),
            "profile_id": self.profile_id,
        }


def _clean_family_names(value: Any) -> Tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        raw = [value]
    elif isinstance(value, Sequence):
        raw = list(value)
    else:
        raise ValueError("family allow/deny list must be a sequence of strings")
    cleaned: List[str] = []
    for item in raw:
        text = str(item or "").strip()
        if not text:
            raise ValueError("family allow/deny entries must be non-empty")
        if text in cleaned:
            raise ValueError(f"duplicate family entry: {text!r}")
        cleaned.append(text)
    return tuple(cleaned)


class PriceV4Trigger:
    """Trigger adapter implementing the shared signal runtime contract."""

    requires_minute_candles = False
    playbook_matcher = None

    def __init__(self, settings: Any, calibration: PriceV4Calibration) -> None:
        if not isinstance(calibration, PriceV4Calibration):
            raise TypeError("price_v4 trigger requires PriceV4Calibration")
        self.settings = settings
        self.calibration = calibration
        self.asset = str(settings.asset.symbol)
        bundle_dir = Path(calibration.bundle_dir)
        verification = verify_bundle(bundle_dir)
        if not verification.get("ok"):
            raise ValueError(
                "price_v4 bundle failed verification: "
                + "; ".join(verification.get("issues") or [])
            )
        self.bundle = load_bundle(bundle_dir)
        manifest = self.bundle.get("manifest") or {}
        self.bundle_id = str(manifest.get("bundle_id") or calibration.bundle_id)
        self.evidence_status = str(manifest.get("evidence_status") or "")
        self.production_ready = bool(manifest.get("production_ready"))
        self.allow_watch = bool(calibration.allow_watch_families)
        if self.allow_watch and str(getattr(settings, "account_kind", "") or "") != "demo":
            raise ValueError("price_v4 allow_watch_families is permitted only for demo accounts")
        self.require_production_evidence = not self.allow_watch
        self.enabled_families = _clean_family_names(calibration.enabled_families)
        self.disabled_families = _clean_family_names(calibration.disabled_families)
        overlap = set(self.enabled_families) & set(self.disabled_families)
        if overlap:
            raise ValueError(
                f"price_v4 enabled_families and disabled_families overlap: {sorted(overlap)}"
            )
        all_families = [
            dict(item)
            for item in (self.bundle.get("playbook") or {}).get("families") or []
            if isinstance(item, Mapping) and str(item.get("asset") or "") == self.asset
        ]
        known_ids = {
            str(item.get("family_id"))
            for item in all_families
        }
        for requested in (*self.enabled_families, *self.disabled_families):
            if requested not in known_ids:
                raise ValueError(
                    f"price_v4 family {requested!r} is not defined for asset {self.asset!r}; "
                    f"known asset families: {sorted(known_ids)}"
                )
        selected: List[Dict[str, Any]] = []
        for family in all_families:
            family_id = str(family.get("family_id") or "")
            if self.enabled_families and family_id not in self.enabled_families:
                continue
            if family_id in self.disabled_families:
                continue
            status = str(family.get("status") or "excluded")
            if status not in ("production", "watch"):
                continue
            if status == "watch" and not self.allow_watch:
                continue
            selected.append(family)
        if not selected:
            raise ValueError(
                f"price_v4 bundle has no enabled family for asset {self.asset!r} "
                f"(enabled={self.enabled_families}, disabled={self.disabled_families}, "
                f"allow_watch_families={self.allow_watch}, evidence_status={self.evidence_status!r})"
            )
        self.families = selected
        self._policy = BlitzPolicy(bar_seconds=PRICE_V4_BAR_SECONDS)
        schedule = getattr(settings.asset, "schedule", None)
        self._schedule = schedule
        self._bars: deque[Tuple[float, float, float, float, float, float]] = deque(
            maxlen=PRICE_V4_MAX_BARS
        )
        self._current_bucket: Optional[float] = None
        self._cur_open = 0.0
        self._cur_high = 0.0
        self._cur_low = 0.0
        self._cur_close = 0.0
        self._cur_volume = 0.0
        self._last_extreme_ts: Dict[str, Optional[float]] = {
            str(f.get("family_id")): None for f in selected
        }
        self._last_entry_ts: Dict[str, Optional[float]] = {
            str(f.get("family_id")): None for f in selected
        }
        self._pending_signal: Optional[Signal] = None
        self.last_rejection: Optional[Dict[str, Any]] = None
        self._last_features: Dict[str, Optional[float]] = {}
        self._last_bar_ts: Optional[float] = None

    # -- runtime contract -------------------------------------------------

    @property
    def last_family_ids(self) -> Tuple[str, ...]:
        return tuple(str(f.get("family_id") or "") for f in self.families)

    def _bar_rows(self) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        rows = list(self._bars)
        if not rows:
            empty = np.zeros(0, dtype=np.float64)
            return empty, empty, empty, empty, empty
        arr = np.asarray(rows, dtype=np.float64)
        return arr[:, 0], arr[:, 1], arr[:, 2], arr[:, 3], arr[:, 4]

    def _contiguous_bar_count(self) -> int:
        if not self._bars:
            return 0
        timestamps = [float(row[0]) for row in self._bars]
        count = 1
        for index in range(len(timestamps) - 1, 0, -1):
            if abs((timestamps[index] - timestamps[index - 1]) - PRICE_V4_BAR_SECONDS) <= 1e-6:
                count += 1
            else:
                break
        return count

    def warmup_payload(self, *, now: Optional[float] = None) -> Dict[str, Any]:
        contiguous = self._contiguous_bar_count()
        total = len(self._bars)
        ready = contiguous >= PRICE_V4_MIN_BARS
        eta: Optional[float] = None
        if not ready:
            remaining = max(0, PRICE_V4_MIN_BARS - contiguous)
            eta = round(remaining * PRICE_V4_BAR_SECONDS, 1)
        reason = "" if ready else "v4_bars_warming"
        return {
            "bars_collected": total,
            "contiguous_bars": contiguous,
            "bars_required": PRICE_V4_MIN_BARS,
            "completed_candles": contiguous,
            "required_candles": PRICE_V4_MIN_BARS,
            "covered_candles": contiguous,
            "required_covered_candles": PRICE_V4_MIN_BARS,
            "forming_start": self._current_bucket,
            "forming_ticks": 0,
            "gap_active": False,
            "last_completed_start": self._last_bar_ts,
            "last_error": "",
            "snapshot_ready": ready,
            "market_ready": ready,
            "tick_profiles_ready": ready,
            "candles_ready": ready,
            "structure_ready": ready,
            "hour_control_ready": False,
            "hour_edges_ready": False,
            "warmup_reason": reason,
            "eta_seconds": eta,
            "market_state_started_at": None,
        }

    def reset_runtime_state(self) -> None:
        self._bars.clear()
        self._current_bucket = None
        self._cur_open = self._cur_high = self._cur_low = self._cur_close = 0.0
        self._cur_volume = 0.0
        self._pending_signal = None
        self._last_features = {}
        self._last_bar_ts = None
        # Keep last_extreme_ts/last_entry_ts: cooldown/freshness memory should
        # not be erased by a feed interruption.

    reset = reset_runtime_state

    def on_trade_settled(self, trade: Any) -> None:
        # The playbook cooldown is based on emitted entries; settlement does not
        # need to mutate family state.
        return None

    def _bump(self, state: RuntimeState, key: str) -> None:
        funnel = getattr(state, "event_funnel", None)
        if funnel is None:
            funnel = {}
            state.event_funnel = funnel
        funnel[key] = int(funnel.get(key, 0) or 0) + 1

    def _matches_setup(self, family: Mapping[str, Any], features: Mapping[str, Any]) -> Optional[float]:
        setup = family.get("setup") or {}
        feature = str(setup.get("feature") or "")
        raw = features.get(feature)
        if raw is None:
            return None
        try:
            value = float(raw)
            threshold = float(setup.get("threshold"))
        except (TypeError, ValueError):
            return None
        if not math.isfinite(value) or not math.isfinite(threshold):
            return None
        operator = str(setup.get("operator") or ">=")
        if operator == ">=":
            ok = value >= threshold
        elif operator == ">":
            ok = value > threshold
        elif operator == "<=":
            ok = value <= threshold
        elif operator == "<":
            ok = value < threshold
        else:
            ok = False
        return value if ok else None

    def _last_feature_dict(self) -> Dict[str, Optional[float]]:
        ts, open_, high, low, close = self._bar_rows()
        features = compute_price_features(
            ts, open_, high, low, close, bar_seconds=PRICE_V4_BAR_SECONDS
        )
        result: Dict[str, Optional[float]] = {}
        for name in PRICE_FEATURE_NAMES:
            values = features.get(name)
            if values is None or len(values) == 0:
                result[name] = None
                continue
            value = float(values[-1])
            result[name] = round(value, 12) if math.isfinite(value) else None
        return result

    def _finalize_current_bar(self, state: RuntimeState, tick: TickData) -> Optional[Signal]:
        if self._current_bucket is None:
            return None
        bar = (
            float(self._current_bucket),
            float(self._cur_open),
            float(self._cur_high),
            float(self._cur_low),
            float(self._cur_close),
            float(self._cur_volume),
        )
        self._bars.append(bar)
        self._last_bar_ts = float(self._current_bucket)
        self._bump(state, "v4_bars")
        contiguous = self._contiguous_bar_count()
        if contiguous < PRICE_V4_MIN_BARS:
            self.last_rejection = {
                "gate": "v4_bars_warming",
                "reason": f"v4 5s bars warming {contiguous}/{PRICE_V4_MIN_BARS}",
            }
            return None
        features = self._last_feature_dict()
        self._last_features = features
        signal_ts = float(self._current_bucket) + PRICE_V4_BAR_SECONDS
        tick_time = float(getattr(tick, "timestamp_ms", 0) or 0) / 1000.0
        if tick_time - signal_ts > 2.0:
            self.last_rejection = {
                "gate": "v4_stale_bar_close",
                "reason": (
                    f"bar close {signal_ts:.3f} is stale versus tick {tick_time:.3f}; "
                    "no late entry"
                ),
            }
            return None
        schedule_ok = self._schedule is None or bool(
            self._schedule.entry_allowed(signal_ts)
        )
        payout_value = float(getattr(state, "payout_rate", 0.0) or 0.0)
        payout = payout_value if payout_value > 0 else None
        active_trade = bool(getattr(state, "active_trade", None))
        candidates: List[Tuple[float, Signal]] = []
        denied_reasons: List[str] = []
        for family in self.families:
            family_id = str(family.get("family_id") or "")
            feature_value = self._matches_setup(family, features)
            if feature_value is None:
                continue
            previous_extreme = self._last_extreme_ts.get(family_id)
            self._last_extreme_ts[family_id] = signal_ts
            self._bump(state, f"v4_setup:{family_id}")
            if active_trade:
                self._bump(state, "v4_blocked:open_trade")
                denied_reasons.append("open_trade")
                continue
            previous_entry = self._last_entry_ts.get(family_id)
            evaluation = evaluate_v4_candidate(
                self.bundle,
                family_id,
                features,
                payout,
                state={
                    "signal_timestamp": signal_ts,
                    "last_extreme_timestamp": previous_extreme,
                    "last_entry_timestamp": previous_entry,
                    "entry_allowed": bool(schedule_ok),
                },
                require_production_evidence=self.require_production_evidence,
            )
            if evaluation.get("admission") != "allow":
                self._bump(state, "v4_denied")
                denied_reasons.extend(
                    f"{family_id}:{reason}" for reason in evaluation.get("reasons") or []
                )
                continue
            self._bump(state, "v4_admitted")
            probability = float(evaluation.get("probability") or 0.0)
            quality = normalize_quality(
                probability,
                calibrated=True,
                probability=probability,
                risk_score=max(0.0, min(0.99, 1.0 - probability)),
            )
            side = str(family.get("side") or "PUT").upper()
            setup_type = f"V4_{family_id}"
            validity = max(1, min(int(self.calibration.signal_valid_for_seconds), int(EXPIRY_SECONDS)))
            context = {
                "asset": self.asset,
                "entry_price": float(tick.current_price),
                "duration_seconds": int(EXPIRY_SECONDS),
                "position_type": "mean_reversion",
                "trade_type": "mean_reversion",
                "setup_type": setup_type,
                "family_id": family_id,
                "trigger_context": family_id,
                "engine": PRICE_V4_ENGINE,
                "mode": PRICE_V4_MODE,
                "model_generation": "v4-price",
                "feature_schema_version": PRICE_FEATURE_SCHEMA_VERSION,
                "probability": quality.probability,
                "confidence_is_calibrated_probability": True,
                "signal_timestamp": signal_ts,
                "bar_timestamp": float(self._current_bucket),
                "payout_rate": payout,
                "v4": {
                    "bundle_id": self.bundle_id,
                    "bundle_dir": self.calibration.bundle_dir,
                    "evidence_status": self.evidence_status,
                    "production_ready": self.production_ready,
                    "family_id": family_id,
                    "family_status": family.get("status"),
                    "allow_watch_families": self.allow_watch,
                    "require_production_evidence": self.require_production_evidence,
                    "enabled_families": list(self.enabled_families),
                    "disabled_families": list(self.disabled_families),
                    "setup_feature": (family.get("setup") or {}).get("feature"),
                    "setup_value": evaluation.get("setup_value"),
                    "score": evaluation.get("score"),
                    "max_score": evaluation.get("max_score"),
                    "axes": evaluation.get("axes") or [],
                    "probability": evaluation.get("probability"),
                    "expected_value": evaluation.get("expected_value"),
                    "band_id": evaluation.get("band_id"),
                    "band_cap": evaluation.get("band_cap"),
                    "payout_rate": payout,
                    "features": features,
                    "signal_timestamp": signal_ts,
                    "bar_timestamp": float(self._current_bucket),
                    "entry_price": float(tick.current_price),
                },
                "model_receipt": {
                    "engine": PRICE_V4_ENGINE,
                    "model_generation": "v4-price",
                    "bundle_id": self.bundle_id,
                    "family_id": family_id,
                    "evidence_status": self.evidence_status,
                    "production_ready": self.production_ready,
                    "allow_watch_families": self.allow_watch,
                    "score": evaluation.get("score"),
                    "probability": evaluation.get("probability"),
                    "expected_value": evaluation.get("expected_value"),
                    "band_id": evaluation.get("band_id"),
                },
            }
            signal = Signal(
                direction=side,
                asset=self.asset,
                entry_price=float(tick.current_price),
                duration_seconds=int(EXPIRY_SECONDS),
                confidence=quality.confidence,
                probability=quality.probability,
                risk_score=quality.risk_score,
                risk_adjusted_edge=quality.risk_adjusted_edge,
                confidence_is_calibrated_probability=quality.confidence_is_calibrated_probability,
                setup_type=setup_type,
                trigger_context=family_id,
                reasons=[
                    family_id,
                    f"score={evaluation.get('score')}/{evaluation.get('max_score')}",
                    f"ev={evaluation.get('expected_value')}",
                    f"band={evaluation.get('band_id')}",
                ],
                invalidations=[],
                timestamp=signal_ts,
                context_snapshot=context,
                signal_valid_for_seconds=validity,
                signal_expires_at=signal_ts + validity,
                trade_type="mean_reversion",
            )
            candidates.append((probability, signal))
        if candidates:
            # Multiple families on one asset: take the highest calibrated
            # probability; ties keep bundle order deterministically.
            candidates.sort(key=lambda item: item[0], reverse=True)
            chosen = candidates[0][1]
            family_id = str(chosen.trigger_context or "")
            self._last_entry_ts[family_id] = signal_ts
            self.last_rejection = None
            return chosen
        if denied_reasons:
            self.last_rejection = {
                "gate": "v4_denied",
                "reason": "; ".join(denied_reasons),
                "reasons": denied_reasons,
            }
        elif self.last_rejection is None or not str(self.last_rejection.get("gate") or "").startswith("v4_"):
            self.last_rejection = {
                "gate": "v4_no_setup",
                "reason": "No enabled v4 family matched fresh setup on bar close",
            }
        return None

    def update_from_context(self, tick: TickData, state: RuntimeState) -> None:
        self._pending_signal = None
        tick_time = float(getattr(tick, "timestamp_ms", 0) or 0) / 1000.0
        price = float(getattr(tick, "current_price", 0.0) or 0.0)
        if tick_time <= 0.0 or price <= 0.0 or not math.isfinite(price):
            return
        bucket = math.floor(tick_time / PRICE_V4_BAR_SECONDS) * PRICE_V4_BAR_SECONDS
        if self._current_bucket is None:
            self._start_bar(bucket, price)
            return
        if bucket == self._current_bucket:
            self._cur_high = max(self._cur_high, price)
            self._cur_low = min(self._cur_low, price)
            self._cur_close = price
            self._cur_volume += 1.0
            return
        if bucket < self._current_bucket:
            return
        # A new bucket arrived: the prior 5s bar is complete.
        signal = self._finalize_current_bar(state, tick)
        if signal is not None:
            self._pending_signal = signal
        self._start_bar(bucket, price)

    def _start_bar(self, bucket: float, price: float) -> None:
        self._current_bucket = float(bucket)
        self._cur_open = float(price)
        self._cur_high = float(price)
        self._cur_low = float(price)
        self._cur_close = float(price)
        self._cur_volume = 1.0

    def generate_signal(
        self,
        *,
        tick: TickData,
        state: RuntimeState,
    ) -> Optional[Signal]:
        signal = self._pending_signal
        self._pending_signal = None
        if signal is not None:
            return signal
        if self.last_rejection is None:
            self.last_rejection = {
                "gate": "v4_no_signal",
                "reason": "No v4 signal on this tick; waiting for next 5s bar close",
            }
        return None


__all__ = [
    "PRICE_V4_ENGINE",
    "PRICE_V4_MODE",
    "PRICE_V4_MIN_BARS",
    "PriceV4Calibration",
    "PriceV4Trigger",
]
