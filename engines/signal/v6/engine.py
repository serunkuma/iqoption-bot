"""Shared Signal Engine v6 trigger.

Owns 5s bar construction, schedule/quiet/cooldown state, adapter dispatch,
manual/trained decision heads, and signal/decision context. Breaks out of the
legacy `price_v4` and `event_driven` trigger implementations into one v6 path.
"""

from __future__ import annotations

import math
from collections import deque
from typing import Any, Dict, List, Mapping, Optional, Tuple

import numpy as np

from engines.contracts import RuntimeState, Signal, TickData
from engines.signal.event_driven.playbook_v4 import (
    BlitzPolicy,
    PRICE_FEATURE_NAMES,
    PRICE_FEATURE_SCHEMA_VERSION,
    compute_price_features,
    expected_value,
)
from engines.signal.event_driven.manual_decision import classify_probability_band
from engines.signal.event_driven.playbook_matcher import (
    load_matcher_policy,
    sorted_probability_bands,
)
from engines.signal.event_driven.v6_labels import EXPIRY_SECONDS
from engines.signal.quality import normalize_quality

from .adapters.playbook_v4 import PlaybookV4Adapter
from .calibration import SignalV6Calibration
from .contracts import (
    BAR_SECONDS,
    MAX_BARS,
    MIN_BARS,
    SIGNAL_V6_ENGINE,
)
from .heads.manual import ManualHead
from .heads.trained import TrainedHead
from .package import SignalV6TrainedPackage, load_v6_trained_package


class SignalEngineV6:
    """Shared trigger implementing the runtime signal contract for v6."""

    requires_minute_candles = False
    playbook_matcher = None
    supports_dynamic_stake = True
    observation_grid = "5s"

    def __init__(self, settings: Any, calibration: SignalV6Calibration) -> None:
        if not isinstance(calibration, SignalV6Calibration):
            raise TypeError("signal_v6 engine requires SignalV6Calibration")
        self.settings = settings
        self.calibration = calibration
        self.asset = str(settings.asset.symbol)
        self.allow_watch = bool(calibration.allow_watch_families)
        self.live_pilot = bool(getattr(calibration, "live_pilot", False))
        if (
            self.allow_watch
            and str(getattr(settings, "account_kind", "") or "") != "demo"
            and not self.live_pilot
        ):
            raise ValueError(
                "signal_v6 allow_watch_families is permitted only for demo accounts "
                "or explicitly listed live_pilot_accounts"
            )
        self.require_production_evidence = not (self.allow_watch or self.live_pilot)
        self.adapter = PlaybookV4Adapter(
            calibration.bundle_dir,
            self.asset,
            allow_watch_families=self.allow_watch,
            enabled_families=calibration.enabled_families,
            disabled_families=calibration.disabled_families,
            require_production_evidence=self.require_production_evidence,
        )
        self.bundle = self.adapter.bundle
        self.bundle_id = self.adapter.bundle_id
        self.evidence_status = self.adapter.evidence_status
        self.production_ready = self.adapter.production_ready
        self.families = self.adapter.families
        self.enabled_families = tuple(calibration.enabled_families)
        self.disabled_families = tuple(calibration.disabled_families)
        self.package: Optional[SignalV6TrainedPackage] = None
        if calibration.mode == "trained":
            package_path = calibration.trained_package_path
            if not package_path:
                raise ValueError("signal_v6 trained mode requires trained_package_path")
            self.package = load_v6_trained_package(
                package_path,
                expected_asset=self.asset,
                bundle=self.bundle,
            )
            self.head: Any = TrainedHead(self.adapter, self.package)
            self.head_id = "trained_v6"
        elif calibration.mode == "manual":
            self.head = ManualHead(self.adapter)
            self.head_id = "manual_v4"
        else:
            raise ValueError(f"unsupported signal_v6 mode: {calibration.mode!r}")
        self._policy = BlitzPolicy(bar_seconds=BAR_SECONDS)
        self._schedule = getattr(settings.asset, "schedule", None)
        self._bars: deque[Tuple[float, float, float, float, float, float]] = deque(
            maxlen=MAX_BARS
        )
        self._current_bucket: Optional[float] = None
        self._cur_open = 0.0
        self._cur_high = 0.0
        self._cur_low = 0.0
        self._cur_close = 0.0
        self._cur_volume = 0.0
        self._last_extreme_ts: Dict[str, Optional[float]] = {
            str(f.get("family_id")): None for f in self.families
        }
        self._last_entry_ts: Dict[str, Optional[float]] = {
            str(f.get("family_id")): None for f in self.families
        }
        self._pending_signal: Optional[Signal] = None
        self.last_rejection: Optional[Dict[str, Any]] = None
        self._last_features: Dict[str, Optional[float]] = {}
        self._last_bar_ts: Optional[float] = None
        self._sizing_enabled = False
        self._sizing_bands: Tuple[Mapping[str, Any], ...] = ()
        self._conviction_weights: Dict[str, float] = {}
        self._probability_edge_target = 0.65
        self._sizing_policy_meta: Dict[str, Any] = {}
        self._load_sizing_policy()

    def _load_sizing_policy(self) -> None:
        playbook_settings = getattr(self.settings, "playbook", None)
        dynamic = getattr(
            getattr(self.settings, "execution", None), "dynamic_stake", None
        )
        dynamic_enabled = bool(getattr(dynamic, "enabled", False))
        if playbook_settings is None or not bool(
            getattr(playbook_settings, "enabled", False)
        ):
            if dynamic_enabled:
                raise ValueError("signal_v6 dynamic stake requires playbook.enabled")
            return
        try:
            policy = load_matcher_policy(
                getattr(playbook_settings, "policy_path", None),
                repo_root=getattr(self.settings, "repo_root", None),
            )
        except Exception as exc:
            raise ValueError(
                f"signal_v6 cannot load matcher sizing policy: {exc}"
            ) from exc
        bands = sorted_probability_bands(policy.payload.get("probability_bands") or ())
        weights = {
            str(key): float(value)
            for key, value in (policy.payload.get("conviction_weights") or {}).items()
        }
        if not bands or not weights:
            raise ValueError("signal_v6 matcher sizing policy is incomplete")
        self._sizing_bands = tuple(bands)
        self._conviction_weights = weights
        self._probability_edge_target = float(
            policy.payload.get("probability_edge_target", 0.65)
        )
        self._sizing_policy_meta = {
            "policy_id": policy.policy_id,
            "policy_version": policy.policy_version,
            "policy_sha256": policy.sha256,
        }
        self._sizing_enabled = True

    @property
    def mode(self) -> str:
        return self.calibration.mode

    @property
    def feature_schema_version(self) -> str:
        if self.calibration.feature_schema_version:
            return self.calibration.feature_schema_version
        return PRICE_FEATURE_SCHEMA_VERSION

    @property
    def last_family_ids(self) -> Tuple[str, ...]:
        return tuple(str(f.get("family_id") or "") for f in self.families)

    def _bar_rows(
        self,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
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
            if abs((timestamps[index] - timestamps[index - 1]) - BAR_SECONDS) <= 1e-6:
                count += 1
            else:
                break
        return count

    def warmup_payload(self, *, now: Optional[float] = None) -> Dict[str, Any]:
        contiguous = self._contiguous_bar_count()
        total = len(self._bars)
        ready = contiguous >= MIN_BARS
        eta: Optional[float] = None
        if not ready:
            remaining = max(0, MIN_BARS - contiguous)
            eta = round(remaining * BAR_SECONDS, 1)
        reason = "" if ready else "v6_bars_warming"
        return {
            "bars_collected": total,
            "contiguous_bars": contiguous,
            "bars_required": MIN_BARS,
            "completed_candles": contiguous,
            "required_candles": MIN_BARS,
            "covered_candles": contiguous,
            "required_covered_candles": MIN_BARS,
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

    reset = reset_runtime_state

    def on_trade_settled(self, trade: Any) -> None:
        return None

    def _bump(self, state: RuntimeState, key: str) -> None:
        funnel = getattr(state, "event_funnel", None)
        if funnel is None:
            funnel = {}
            state.event_funnel = funnel
        funnel[key] = int(funnel.get(key, 0) or 0) + 1

    def _matches_setup(
        self, family: Mapping[str, Any], features: Mapping[str, Any]
    ) -> Optional[float]:
        return self.adapter.setup_value(family, features)

    def _last_feature_dict(self) -> Dict[str, Optional[float]]:
        ts, open_, high, low, close = self._bar_rows()
        features = compute_price_features(
            ts, open_, high, low, close, bar_seconds=BAR_SECONDS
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

    def _build_playbook_decision(
        self,
        *,
        family: Mapping[str, Any],
        evaluation: Mapping[str, Any],
        playbook_fields: Mapping[str, Any],
        payout: Optional[float],
        probability: float,
    ) -> Optional[Dict[str, Any]]:
        """Build the matcher-policy compatible sizing decision for dynamic stake.

        The canonical v2 probability bands cap dynamic stake; conviction is the
        weighted blend of the v4 scorecard strength, normalized axis strength,
        probability edge over payout breakeven, and setup alignment (1.0 for an
        admitted setup). The full decision is causal and journaled.
        """

        if not self._sizing_enabled:
            return None
        p = max(0.0, min(1.0, float(probability)))
        band = classify_probability_band(p, self._sizing_bands)
        band_id = str((band or {}).get("id") or "unknown")
        band_admission = str((band or {}).get("admission") or "deny").lower()
        raw_band_cap = float((band or {}).get("cap") or 1.0)
        try:
            score = float(playbook_fields.get("score") or 0.0)
        except (TypeError, ValueError):
            score = 0.0
        try:
            max_score = float(playbook_fields.get("max_score") or 0.0)
        except (TypeError, ValueError):
            max_score = 0.0
        score_margin = (
            max(0.0, min(1.0, score / max_score)) if max_score > 0 else 0.0
        )
        axes = playbook_fields.get("axes") or []
        axis_total = 0.0
        axis_points = 0.0
        axis_components: List[Dict[str, Any]] = []
        for axis in axes:
            if not isinstance(axis, Mapping):
                continue
            try:
                max_points = max(0.0, float(axis.get("max_points") or 0.0))
                points = max(0.0, float(axis.get("points") or 0.0))
            except (TypeError, ValueError):
                continue
            if max_points <= 0.0:
                continue
            points = min(points, max_points)
            axis_total += max_points
            axis_points += points
            axis_components.append(
                {
                    "axis": axis.get("axis"),
                    "points": points,
                    "max_points": max_points,
                    "fraction": round(points / max_points, 6),
                }
            )
        weighted_axis_score = (
            max(0.0, min(1.0, axis_points / axis_total))
            if axis_total > 0.0
            else score_margin
        )
        payout_value = float(payout) if payout is not None and payout > 0.0 else 0.0
        breakeven = 1.0 / (1.0 + payout_value) if payout_value > 0.0 else 0.543478
        edge_target = max(breakeven + 1e-6, self._probability_edge_target)
        probability_edge = max(
            0.0, min(1.0, (p - breakeven) / (edge_target - breakeven))
        )
        components = {
            "score_margin": round(score_margin, 6),
            "weighted_axis_score": round(weighted_axis_score, 6),
            "probability_edge": round(probability_edge, 6),
            "alignment": 1.0,
        }
        weights = dict(self._conviction_weights)
        weight_sum = sum(weights.values()) or 1.0
        conviction = max(
            0.0,
            min(
                1.0,
                sum(
                    (weight / weight_sum) * float(components.get(name, 0.0))
                    for name, weight in weights.items()
                ),
            ),
        )
        eligible = band_admission != "deny" and band_id != "below_breakeven"
        effective_band_cap = raw_band_cap if eligible else 1.0
        if not eligible:
            conviction = 0.0
        sizing = {
            "conviction": round(conviction, 6),
            "band_id": band_id,
            "probability_band": band_id,
            "admission": "allow" if eligible else "deny",
            "band_cap": effective_band_cap,
            "raw_band_cap": raw_band_cap,
            "probability_used": round(p, 6),
            "probability_source": (
                "signal_v6_trained_model"
                if self.mode == "trained"
                else "signal_v6_manual_playbook"
            ),
            "components": components,
            "axes": axis_components,
            "weights": {
                key: round(value / weight_sum, 6)
                for key, value in weights.items()
            },
            "weighted_axis_score": round(weighted_axis_score, 6),
            "playbook_confidence_weight": 1.0 if eligible else 0.0,
            "payout_rate": payout_value,
            "breakeven_probability": round(breakeven, 6),
        }
        return {
            "schema_version": "1.0.0",
            "playbook_id": self.bundle_id,
            "status": family.get("status"),
            "decision": "pass" if eligible else "blocked",
            "eligible": eligible,
            "confidence": 1.0 if eligible else 0.0,
            "policy": dict(self._sizing_policy_meta),
            "sizing": sizing,
            "source": "signal_v6",
        }

    def _build_signal(
        self,
        *,
        tick: TickData,
        family: Mapping[str, Any],
        features: Mapping[str, Optional[float]],
        evaluation: Mapping[str, Any],
        signal_ts: float,
        payout: Optional[float],
    ) -> Signal:
        family_id = str(family.get("family_id") or "")
        side = str(family.get("side") or "PUT").upper()
        probability = float(evaluation.get("probability") or 0.0)
        quality = normalize_quality(
            probability,
            calibrated=True,
            probability=probability,
            risk_score=max(0.0, min(0.99, 1.0 - probability)),
        )
        if self.mode == "trained":
            setup_type = f"V6_{family_id}"
            trade_type = "signal_v6_trained"
            model_generation = "signal_v6_trained"
        else:
            setup_type = f"V4_{family_id}"
            trade_type = "mean_reversion"
            model_generation = "signal_v6_manual"
        validity = max(
            1,
            min(int(self.calibration.signal_valid_for_seconds), int(EXPIRY_SECONDS)),
        )
        playbook_fields = evaluation.get("playbook") if isinstance(evaluation.get("playbook"), Mapping) else None
        if playbook_fields is None:
            playbook_fields = {
                "score": evaluation.get("score"),
                "max_score": evaluation.get("max_score"),
                "axes": evaluation.get("axes") or [],
                "probability": evaluation.get("probability"),
                "expected_value": evaluation.get("expected_value"),
            }
        v4_block = {
            "bundle_id": self.bundle_id,
            "bundle_dir": self.calibration.bundle_dir,
            "evidence_status": self.evidence_status,
            "production_ready": self.production_ready,
            "family_id": family_id,
            "family_status": family.get("status"),
            "allow_watch_families": self.allow_watch,
            "live_pilot": self.live_pilot,
            "require_production_evidence": self.require_production_evidence,
            "enabled_families": list(self.enabled_families),
            "disabled_families": list(self.disabled_families),
            "setup_feature": (family.get("setup") or {}).get("feature"),
            "setup_value": evaluation.get("setup_value"),
            "score": playbook_fields.get("score"),
            "max_score": playbook_fields.get("max_score"),
            "axes": playbook_fields.get("axes") or [],
            "probability": playbook_fields.get("probability"),
            "expected_value": playbook_fields.get("expected_value"),
            "band_id": evaluation.get("band_id") if self.mode == "manual" else None,
            "band_cap": evaluation.get("band_cap") if self.mode == "manual" else None,
            "payout_rate": payout,
            "features": dict(features),
            "signal_timestamp": signal_ts,
            "bar_timestamp": float(self._current_bucket),
            "entry_price": float(tick.current_price),
        }
        model_receipt: Dict[str, Any] = {
            "engine": SIGNAL_V6_ENGINE,
            "mode": self.mode,
            "decision_head": self.head_id,
            "model_generation": model_generation,
            "bundle_id": self.bundle_id,
            "family_id": family_id,
            "evidence_status": self.evidence_status,
            "production_ready": self.production_ready,
            "allow_watch_families": self.allow_watch,
            "live_pilot": self.live_pilot,
            "score": evaluation.get("score"),
            "playbook_probability": playbook_fields.get("probability"),
            "probability": evaluation.get("probability"),
            "expected_value": evaluation.get("expected_value"),
            "band_id": evaluation.get("band_id"),
        }
        playbook_decision = self._build_playbook_decision(
            family=family,
            evaluation=evaluation,
            playbook_fields=playbook_fields,
            payout=payout,
            probability=probability,
        )
        context: Dict[str, Any] = {
            "asset": self.asset,
            "entry_price": float(tick.current_price),
            "duration_seconds": int(EXPIRY_SECONDS),
            "position_type": "mean_reversion",
            "trade_type": trade_type,
            "setup_type": setup_type,
            "family_id": family_id,
            "trigger_context": family_id,
            "engine": SIGNAL_V6_ENGINE,
            "mode": self.mode,
            "live_pilot": self.live_pilot,
            "model_generation": model_generation,
            "feature_schema_version": self.feature_schema_version,
            "probability": quality.probability,
            "confidence_is_calibrated_probability": True,
            "signal_timestamp": signal_ts,
            "bar_timestamp": float(self._current_bucket),
            "payout_rate": payout,
            "v4": v4_block,
            "model_receipt": model_receipt,
        }
        if playbook_decision is not None:
            context["playbook_decision"] = playbook_decision
        if self.mode == "trained":
            model = evaluation.get("model")
            if isinstance(model, Mapping):
                model_receipt.update(dict(model))
                context["signal_v6"] = {
                    "engine": SIGNAL_V6_ENGINE,
                    "mode": "trained",
                    "head": self.head_id,
                    "live_pilot": self.live_pilot,
                    "package": dict(model),
                    "playbook": dict(playbook_fields),
                    "decision": {
                        "admission": evaluation.get("admission"),
                        "reasons": list(evaluation.get("reasons") or []),
                        "probability": evaluation.get("probability"),
                        "expected_value": evaluation.get("expected_value"),
                        "band_id": evaluation.get("band_id"),
                    },
                    "sizing": (
                        dict(playbook_decision["sizing"])
                        if playbook_decision is not None
                        else None
                    ),
                }
        else:
            context["signal_v6"] = {
                "engine": SIGNAL_V6_ENGINE,
                "mode": "manual",
                "head": self.head_id,
                "live_pilot": self.live_pilot,
                "playbook": dict(playbook_fields),
                "sizing": (
                    dict(playbook_decision["sizing"])
                    if playbook_decision is not None
                    else None
                ),
            }
        return Signal(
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
            trade_type=trade_type,
        )

    def _finalize_current_bar(
        self, state: RuntimeState, tick: TickData
    ) -> Optional[Signal]:
        if self._current_bucket is None:
            return None
        self._bars.append(
            (
                float(self._current_bucket),
                float(self._cur_open),
                float(self._cur_high),
                float(self._cur_low),
                float(self._cur_close),
                float(self._cur_volume),
            )
        )
        self._last_bar_ts = float(self._current_bucket)
        self._bump(state, "v6_bars")
        contiguous = self._contiguous_bar_count()
        if contiguous < MIN_BARS:
            self.last_rejection = {
                "gate": "v6_bars_warming",
                "reason": f"v6 5s bars warming {contiguous}/{MIN_BARS}",
            }
            return None
        features = self._last_feature_dict()
        self._last_features = features
        signal_ts = float(self._current_bucket) + BAR_SECONDS
        tick_time = float(getattr(tick, "timestamp_ms", 0) or 0) / 1000.0
        if tick_time - signal_ts > 2.0:
            self.last_rejection = {
                "gate": "v6_stale_bar_close",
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
            self._bump(state, f"v6_setup:{family_id}")
            if active_trade:
                self._bump(state, "v6_blocked:open_trade")
                denied_reasons.append("open_trade")
                continue
            previous_entry = self._last_entry_ts.get(family_id)
            state_map = {
                "signal_timestamp": signal_ts,
                "last_extreme_timestamp": previous_extreme,
                "last_entry_timestamp": previous_entry,
                "entry_allowed": bool(schedule_ok),
            }
            evaluation = self.head.evaluate(
                family_id,
                features,
                payout,
                state=state_map,
                require_production_evidence=self.require_production_evidence,
            )
            if evaluation.get("admission") != "allow":
                self._bump(state, "v6_denied")
                denied_reasons.extend(
                    f"{family_id}:{reason}"
                    for reason in evaluation.get("reasons") or []
                )
                continue
            self._bump(state, "v6_admitted")
            signal = self._build_signal(
                tick=tick,
                family=family,
                features=features,
                evaluation=evaluation,
                signal_ts=signal_ts,
                payout=payout,
            )
            candidates.append((float(evaluation.get("probability") or 0.0), signal))
        if candidates:
            candidates.sort(key=lambda item: item[0], reverse=True)
            chosen = candidates[0][1]
            family_id = str(chosen.trigger_context or "")
            self._last_entry_ts[family_id] = signal_ts
            self.last_rejection = None
            return chosen
        if denied_reasons:
            self.last_rejection = {
                "gate": "v6_denied",
                "reason": "; ".join(denied_reasons),
                "reasons": denied_reasons,
            }
        elif self.last_rejection is None or not str(
            self.last_rejection.get("gate") or ""
        ).startswith("v6_"):
            self.last_rejection = {
                "gate": "v6_no_setup",
                "reason": "No enabled signal_v6 family matched fresh setup on bar close",
            }
        return None

    def update_from_context(self, tick: TickData, state: RuntimeState) -> None:
        self._pending_signal = None
        tick_time = float(getattr(tick, "timestamp_ms", 0) or 0) / 1000.0
        price = float(getattr(tick, "current_price", 0.0) or 0.0)
        if tick_time <= 0.0 or price <= 0.0 or not math.isfinite(price):
            return
        bucket = math.floor(tick_time / BAR_SECONDS) * BAR_SECONDS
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
                "gate": "v6_no_signal",
                "reason": "No signal_v6 signal on this tick; waiting for next 5s bar close",
            }
        return None


__all__ = ["SignalEngineV6"]
