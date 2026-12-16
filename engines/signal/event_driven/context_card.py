"""Causal, deterministic context card for event-driven candidates.

The card is a human-readable and machine-readable snapshot of everything the
manual (and later trained) selection path knows at trigger time:

* location against the 3-candle value area
* a transparent auction-state label
* short-term structure and one-hour break state
* volatility state
* the causal 180-second pre-trigger tick walk
* session phase
* candidate-level model / manual score opinion

Nothing in this module looks at future ticks, labels, outcomes, or trades.  It
is pure except for reading the supplied snapshot/event/schedule values, so it
can be reused by live serving, offline replay, and report tooling.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .feature_schema import EVENT_TYPES
from .path_features import (
    PATH_MODEL_FEATURE_SCHEMA_VERSION,
    build_model_features,
    path_context_from_source,
)
from .tick_walk import summarize_tick_walk

CONTEXT_CARD_SCHEMA_VERSION = "1.1.0"
CONTEXT_CARD_POLICY_VERSION = "1"


def _finite(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _q(value: Optional[float]) -> Optional[float]:
    return None if value is None else round(float(value), 10)


def _safe_json(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _safe_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_safe_json(item) for item in value]
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        return value
    return str(value)


@dataclass(frozen=True)
class ContextCardPolicy:
    """Documented thresholds behind the card's derived labels."""

    version: str = CONTEXT_CARD_POLICY_VERSION
    session_first_hour_minutes: float = 60.0
    session_close_minutes: float = 60.0
    volatility_dead_atr_pct: float = 0.015
    volatility_active_atr_pct: float = 0.020
    expanding_ratio: float = 1.25
    contracting_ratio: float = 0.80
    trend_roc_min: float = 0.30
    trend_overlap_max: float = 0.55
    trend_migration_min: float = 0.10
    acceptance_min: float = 0.50
    acceptance_outside_time_min: float = 0.50
    rejection_outside_time_min: float = 0.30
    rejection_acceptance_max: float = 0.40
    balance_overlap_min: float = 0.55
    balance_migration_max: float = 0.25

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "session_first_hour_minutes": self.session_first_hour_minutes,
            "session_close_minutes": self.session_close_minutes,
            "volatility_dead_atr_pct": self.volatility_dead_atr_pct,
            "volatility_active_atr_pct": self.volatility_active_atr_pct,
            "expanding_ratio": self.expanding_ratio,
            "contracting_ratio": self.contracting_ratio,
            "trend_roc_min": self.trend_roc_min,
            "trend_overlap_max": self.trend_overlap_max,
            "trend_migration_min": self.trend_migration_min,
            "acceptance_min": self.acceptance_min,
            "acceptance_outside_time_min": self.acceptance_outside_time_min,
            "rejection_outside_time_min": self.rejection_outside_time_min,
            "rejection_acceptance_max": self.rejection_acceptance_max,
            "balance_overlap_min": self.balance_overlap_min,
            "balance_migration_max": self.balance_migration_max,
        }

    @classmethod
    def from_mapping(cls, raw: Optional[Mapping[str, Any]]) -> "ContextCardPolicy":
        if not raw:
            return cls()
        allowed = set(cls.__dataclass_fields__)
        unknown = set(raw) - allowed
        if unknown:
            raise ValueError(f"Unknown context card policy keys: {sorted(unknown)}")
        values: Dict[str, Any] = {}
        for key, value in raw.items():
            if key == "version":
                values[key] = str(value)
            else:
                parsed = _finite(value)
                if parsed is None:
                    raise ValueError(f"context card policy {key} must be finite")
                values[key] = float(parsed)
        return cls(**values)


@dataclass(frozen=True)
class ManualContextGate:
    """Optional deterministic vetoes applied to manual candidates."""

    enabled: bool = False
    veto_auction_states: Tuple[str, ...] = ()
    veto_volatility_states: Tuple[str, ...] = ()
    veto_short_term_structures: Tuple[str, ...] = ()
    veto_against_180s_trend: bool = False
    require_180s_walk: bool = False

    @classmethod
    def from_mapping(cls, raw: Optional[Mapping[str, Any]]) -> "ManualContextGate":
        if not raw:
            return cls()
        if not isinstance(raw, Mapping):
            raise ValueError("context_card config must be a mapping")
        allowed = {
            "enabled",
            "veto_auction_states",
            "veto_volatility_states",
            "veto_short_term_structures",
            "veto_against_180s_trend",
            "require_180s_walk",
        }
        unknown = set(raw) - allowed
        if unknown:
            raise ValueError(f"Unknown context_card keys: {sorted(unknown)}")

        def _tuple(name: str) -> Tuple[str, ...]:
            value = raw.get(name, ())
            if isinstance(value, str):
                return (value,)
            if not isinstance(value, (list, tuple)):
                raise ValueError(f"context_card.{name} must be a list of strings")
            return tuple(str(item) for item in value)

        def _bool(name: str) -> bool:
            value = raw.get(name, False)
            if not isinstance(value, bool):
                raise ValueError(f"context_card.{name} must be a boolean")
            return value

        return cls(
            enabled=_bool("enabled"),
            veto_auction_states=_tuple("veto_auction_states"),
            veto_volatility_states=_tuple("veto_volatility_states"),
            veto_short_term_structures=_tuple("veto_short_term_structures"),
            veto_against_180s_trend=_bool("veto_against_180s_trend"),
            require_180s_walk=_bool("require_180s_walk"),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "veto_auction_states": list(self.veto_auction_states),
            "veto_volatility_states": list(self.veto_volatility_states),
            "veto_short_term_structures": list(self.veto_short_term_structures),
            "veto_against_180s_trend": self.veto_against_180s_trend,
            "require_180s_walk": self.require_180s_walk,
        }

    def evaluate(self, card: Mapping[str, Any]) -> List[str]:
        """Return veto reason codes; empty list means the card allows entry."""
        if not self.enabled:
            return []
        failures: List[str] = []
        auction = (card.get("auction_state") or {}).get("label")
        if auction in self.veto_auction_states:
            failures.append(f"context_veto:auction_state_{auction}")
        volatility = (card.get("volatility") or {}).get("state")
        if volatility in self.veto_volatility_states:
            failures.append(f"context_veto:volatility_{volatility}")
        structure = (card.get("structure") or {}).get("short_term")
        if structure in self.veto_short_term_structures:
            failures.append(f"context_veto:structure_{str(structure).replace('/', '_')}")
        walk = card.get("tick_walk_180s") or {}
        if self.require_180s_walk and not walk.get("available"):
            failures.append("context_veto:missing_180s_walk")
        if self.veto_against_180s_trend and walk.get("available") and walk.get("against_side"):
            failures.append("context_veto:against_180s_trend")
        return failures


def collect_source_ticks(
    source: Any,
    *,
    trigger_time: Optional[float] = None,
) -> List[Tuple[float, float]]:
    """Collect causal ticks present in the MarketWindow up to trigger_time."""
    points: List[Tuple[float, float]] = []
    for candle in getattr(source, "completed_candles", ()) or ():
        for tick in getattr(candle, "ticks", ()) or ():
            timestamp = _finite(getattr(tick, "timestamp", None))
            price = _finite(getattr(tick, "price", None))
            if timestamp is None or price is None or price <= 0:
                continue
            if trigger_time is not None and timestamp > trigger_time:
                continue
            points.append((timestamp, price))
    for tick in getattr(source, "forming_ticks", ()) or ():
        timestamp = _finite(getattr(tick, "timestamp", None))
        price = _finite(getattr(tick, "price", None))
        if timestamp is None or price is None or price <= 0:
            continue
        if trigger_time is not None and timestamp > trigger_time:
            continue
        points.append((timestamp, price))
    points.sort(key=lambda item: item[0])
    return points


def _event_feature(event: Any, name: str) -> Optional[float]:
    features = getattr(event, "features", None) or {}
    value = features.get(name)
    return _finite(value)


def _levels(event: Any) -> Dict[str, Optional[float]]:
    raw = getattr(event, "levels", None) or {}
    names = (
        "atr_7",
        "poc_3",
        "vah_3",
        "val_3",
        "high_3",
        "low_3",
        "high_7",
        "low_7",
    )
    return {name: _finite(raw.get(name)) for name in names}


def _location_section(event: Any) -> Dict[str, Any]:
    levels = _levels(event)
    price = _finite(getattr(event, "price", None))
    atr = levels.get("atr_7")
    missing = [name for name, value in levels.items() if value is None]
    if price is None:
        missing.append("price")
    available = not missing
    section: Dict[str, Any] = {
        "available": available,
        "missing": sorted(set(missing)),
        "price": _q(price),
        "levels": {key: _q(value) for key, value in levels.items()},
        "zone_3": _q(_event_feature(event, "zone_3")),
        "trigger_level": getattr(event, "trigger_level", None),
        "outside_value_atr": _q(_event_feature(event, "outside_value_3_atr")),
        "range_pos_8": _q(_event_feature(event, "range_pos_8")),
    }
    if price is not None and atr is not None and atr > 0:
        section["position_vs_value"] = (
            "above_value"
            if levels.get("vah_3") is not None and price > float(levels["vah_3"])
            else "below_value"
            if levels.get("val_3") is not None and price < float(levels["val_3"])
            else "inside_value"
        )
        distances_raw = {}
        distances_atr = {}
        for key in ("poc_3", "vah_3", "val_3", "high_3", "low_3", "high_7", "low_7"):
            value = levels.get(key)
            if value is None:
                continue
            distances_raw[f"dist_{key}"] = _q(price - value)
            distances_atr[f"dist_{key}_atr"] = _q((price - value) / atr)
        section["distances"] = distances_raw
        section["distances_atr"] = distances_atr
        trigger = str(getattr(event, "trigger_level", "") or "")
        section["at_level"] = [trigger] if trigger in levels else []
    else:
        section["position_vs_value"] = "unclear"
        section["distances"] = {}
        section["distances_atr"] = {}
        section["at_level"] = []
    return section


def _auction_state_section(event: Any, policy: ContextCardPolicy) -> Dict[str, Any]:
    names = (
        "va_overlap_3v7",
        "poc_migration_3v7",
        "acceptance_time_ratio",
        "time_outside_value_8",
        "roc_3",
        "roc_7",
    )
    raw = {name: _event_feature(event, name) for name in names}
    evidence = {**raw, "range_pos_8": _event_feature(event, "range_pos_8")}
    missing = [name for name, value in raw.items() if value is None]
    section: Dict[str, Any] = {
        "label": "unclear",
        "rule_id": "missing_inputs" if missing else "",
        "explanation": "",
        "evidence": {key: _q(value) for key, value in evidence.items()},
        "missing": missing,
        "available": not missing,
    }
    if missing:
        section["explanation"] = (
            "Auction state unavailable: missing " + ", ".join(sorted(missing))
        )
        return section

    overlap = float(raw["va_overlap_3v7"])
    migration = float(raw["poc_migration_3v7"])
    acceptance = float(raw["acceptance_time_ratio"])
    outside_time = float(raw["time_outside_value_8"])
    roc3 = float(raw["roc_3"])
    roc7 = float(raw["roc_7"])
    location = _location_section(event)
    position = location["position_vs_value"]

    if (
        abs(roc7) >= policy.trend_roc_min
        and abs(roc3) >= policy.trend_roc_min
        and roc7 * roc3 > 0
        and overlap <= policy.trend_overlap_max
        and abs(migration) >= policy.trend_migration_min
    ):
        direction = "higher" if roc7 > 0 else "lower"
        section.update(
            label="trend",
            rule_id="trend_momentum_value_migration",
            explanation=(
                f"Trend {direction}: ROC7={roc7:.3f} and ROC3={roc3:.3f} agree "
                f"with value migration {migration:.3f} and low 3v7 overlap {overlap:.3f}."
            ),
        )
        return section
    if position != "inside_value":
        if (
            acceptance >= policy.acceptance_min
            and outside_time >= policy.acceptance_outside_time_min
        ):
            section.update(
                label="acceptance",
                rule_id="outside_value_accepted",
                explanation=(
                    f"Price is {position} with acceptance_ratio={acceptance:.3f} "
                    f"and time_outside_value={outside_time:.3f}."
                ),
            )
        else:
            section.update(
                label="probe",
                rule_id="outside_value_probe",
                explanation=(
                    f"Price is {position} but acceptance is not confirmed "
                    f"(acceptance_ratio={acceptance:.3f}, outside_time={outside_time:.3f})."
                ),
            )
        return section
    if (
        outside_time >= policy.rejection_outside_time_min
        and acceptance <= policy.rejection_acceptance_max
    ):
        section.update(
            label="rejection",
            rule_id="returned_inside_value_low_acceptance",
            explanation=(
                f"Price is back inside value after outside_time={outside_time:.3f} "
                f"with low acceptance_ratio={acceptance:.3f}."
            ),
        )
        return section
    if (
        overlap >= policy.balance_overlap_min
        and abs(migration) <= policy.balance_migration_max
    ):
        section.update(
            label="balance",
            rule_id="high_overlap_stable_value",
            explanation=(
                f"Two-sided balance: value overlap={overlap:.3f}, "
                f"POC migration={migration:.3f}."
            ),
        )
        return section
    section.update(
        label="unclear",
        rule_id="inside_value_mixed",
        explanation=(
            f"Inside value but the overlap/migration/acceptance readings do not "
            f"identify balance or rejection (overlap={overlap:.3f}, "
            f"migration={migration:.3f}, acceptance={acceptance:.3f})."
        ),
    )
    return section


def _structure_section(snapshot: Any, event: Any) -> Dict[str, Any]:
    source = getattr(snapshot, "source", None)
    candles = list(getattr(source, "completed_candles", ()) or ())
    missing: List[str] = []
    short_term = "unclear"
    rule_id = "insufficient_candles"
    detail: Dict[str, Any] = {}
    if len(candles) >= 4:
        recent = candles[-4:]
        highs = [float(candle.high) for candle in recent]
        lows = [float(candle.low) for candle in recent]
        closes = [float(candle.close) for candle in recent]
        up_h = sum(1 for i in range(1, 4) if highs[i] > highs[i - 1])
        down_h = sum(1 for i in range(1, 4) if highs[i] < highs[i - 1])
        up_l = sum(1 for i in range(1, 4) if lows[i] > lows[i - 1])
        down_l = sum(1 for i in range(1, 4) if lows[i] < lows[i - 1])
        if up_h >= 3 and up_l >= 2:
            short_term, rule_id = "HH/HL", "last_four_candles_higher_highs_lows"
        elif down_h >= 3 and down_l >= 2:
            short_term, rule_id = "LH/LL", "last_four_candles_lower_highs_lows"
        elif up_h >= 2 and down_l >= 2 or down_h >= 2 and up_l >= 2:
            short_term, rule_id = "mixed", "last_four_candles_mixed_swings"
        else:
            short_term, rule_id = "mixed", "last_four_candles_no_clear_structure"
        detail = {
            "candles": 4,
            "highs": [_q(value) for value in highs],
            "lows": [_q(value) for value in lows],
            "closes": [_q(value) for value in closes],
            "higher_high_steps": up_h,
            "lower_high_steps": down_h,
            "higher_low_steps": up_l,
            "lower_low_steps": down_l,
        }
    else:
        missing.append("completed_candles>=4")

    levels = _levels(event)
    price = _finite(getattr(event, "price", None))
    forming = list(getattr(source, "forming_ticks", ()) or ())
    forming_prices = [
        float(tick.price)
        for tick in forming
        if _finite(getattr(tick, "price", None)) is not None
    ]
    forming_high = max(forming_prices) if forming_prices else price
    forming_low = min(forming_prices) if forming_prices else price
    high3, low3 = levels.get("high_3"), levels.get("low_3")
    breakout_state = "none"
    failed_breakout = False
    breakout_rule = "no_breakout"
    if price is not None and high3 is not None and low3 is not None:
        if price > high3:
            breakout_state, breakout_rule = "breaking_up", "price_above_high_3"
        elif price < low3:
            breakout_state, breakout_rule = "breaking_down", "price_below_low_3"
        elif forming_high is not None and forming_high > high3:
            breakout_state, failed_breakout = "failed_up", True
            breakout_rule = "forming_probe_above_high_3_rejected"
        elif forming_low is not None and forming_low < low3:
            breakout_state, failed_breakout = "failed_down", True
            breakout_rule = "forming_probe_below_low_3_rejected"
    else:
        missing.append("levels_for_breakout")

    structure = getattr(snapshot, "structure", None)
    one_hour = {
        "available": bool(getattr(structure, "ready", False)),
        "ready": bool(getattr(structure, "ready", False)),
        "break_state": getattr(structure, "break_state", "none"),
        "break_direction": int(getattr(structure, "break_direction", 0) or 0),
        "high_1h": _q(_finite(getattr(structure, "high_1h", None))),
        "low_1h": _q(_finite(getattr(structure, "low_1h", None))),
        "reference_high": _q(_finite(getattr(structure, "reference_high", None))),
        "reference_low": _q(_finite(getattr(structure, "reference_low", None))),
        "source": getattr(structure, "source", "partial") if structure is not None else "partial",
    }
    return {
        "available": len(missing) == 0,
        "short_term": short_term,
        "rule_id": rule_id,
        "detail": detail,
        "breakout_state": breakout_state,
        "breakout_rule_id": breakout_rule,
        "failed_breakout": bool(failed_breakout),
        "poc_migration_3v7": _q(_event_feature(event, "poc_migration_3v7")),
        "va_overlap_3v7": _q(_event_feature(event, "va_overlap_3v7")),
        "one_hour": one_hour,
        "missing": sorted(set(missing)),
    }


def _true_ranges(candles: Sequence[Any]) -> List[float]:
    ranges: List[float] = []
    previous_close = None
    for candle in candles:
        high = float(candle.high)
        low = float(candle.low)
        close = float(candle.close)
        if previous_close is None:
            ranges.append(high - low)
        else:
            ranges.append(
                max(high - low, abs(high - previous_close), abs(low - previous_close))
            )
        previous_close = close
    return ranges


def _volatility_section(
    snapshot: Any, event: Any, policy: ContextCardPolicy
) -> Dict[str, Any]:
    levels = _levels(event)
    atr7 = levels.get("atr_7")
    atr_pct = _event_feature(event, "atr_7_pct_price")
    range_3_atr = _event_feature(event, "range_3_atr")
    source = getattr(snapshot, "source", None)
    candles = list(getattr(source, "completed_candles", ()) or ())
    missing: List[str] = []
    recent_avg = prior_avg = ratio = None
    ratio_rule = "insufficient_candles"
    if len(candles) >= 7:
        ranges = _true_ranges(candles[-7:])
        recent_avg = sum(ranges[-3:]) / 3.0
        prior_avg = sum(ranges[:4]) / 4.0
        if prior_avg > 0:
            ratio = recent_avg / prior_avg
            ratio_rule = "recent_3_tr_vs_prior_4_tr"
        else:
            ratio_rule = "prior_range_zero"
    else:
        missing.append("completed_candles>=7")
    if atr7 is None:
        missing.append("atr_7")
    if atr_pct is None:
        missing.append("atr_7_pct_price")
    if range_3_atr is None:
        missing.append("range_3_atr")

    state = "unclear"
    rule_id = "missing_inputs"
    if ratio is not None and ratio >= policy.expanding_ratio:
        state, rule_id = "expanding", "recent_range_ratio_high"
    elif ratio is not None and ratio <= policy.contracting_ratio:
        state, rule_id = "contracting", "recent_range_ratio_low"
    elif atr_pct is not None:
        if atr_pct < policy.volatility_dead_atr_pct:
            state, rule_id = "dead", "atr_pct_below_dead_floor"
        elif atr_pct >= policy.volatility_active_atr_pct:
            state, rule_id = "active", "atr_pct_above_active_floor"
        else:
            state, rule_id = "stable", "atr_pct_between_thresholds"
    return {
        "available": not missing,
        "state": state,
        "rule_id": rule_id,
        "atr_7": _q(atr7),
        "atr_7_pct_price": _q(atr_pct),
        "range_3_atr": _q(range_3_atr),
        "recent_range_ratio": _q(ratio),
        "recent_tr_avg": _q(recent_avg),
        "prior_tr_avg": _q(prior_avg),
        "ratio_rule_id": ratio_rule,
        "missing": sorted(set(missing)),
    }


def _session_section(
    timestamp: float,
    schedule: Any,
    policy: ContextCardPolicy,
) -> Dict[str, Any]:
    section: Dict[str, Any] = {
        "available": False,
        "phase": "unknown",
        "rule_id": "no_schedule",
        "utc": datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat(),
        "local": None,
        "weekday": None,
        "timezone_offset_minutes": None,
        "schedule_available": False,
        "is_open": None,
        "entry_allowed": None,
        "minutes_since_open": None,
        "minutes_to_close": None,
        "news_window": False,
    }
    if schedule is None:
        local = datetime.fromtimestamp(timestamp, tz=timezone.utc)
        section["local"] = local.isoformat()
        section["weekday"] = local.strftime("%a").lower()
        return section
    try:
        offset = int(getattr(schedule, "offset_minutes", 0) or 0)
        zone = timezone(timedelta(minutes=offset))
        local = datetime.fromtimestamp(timestamp, tz=zone)
        section["timezone_offset_minutes"] = offset
        section["local"] = local.isoformat()
        section["weekday"] = local.strftime("%a").lower()
        section["schedule_available"] = True
        is_open = bool(schedule.is_open(timestamp))
        entry_allowed = bool(schedule.entry_allowed(timestamp))
        seconds_since_open = schedule.seconds_since_open(timestamp)
        seconds_to_close = schedule.seconds_to_close(timestamp)
        section["is_open"] = is_open
        section["entry_allowed"] = entry_allowed
        if seconds_since_open is not None:
            section["minutes_since_open"] = _q(float(seconds_since_open) / 60.0)
        if seconds_to_close is not None:
            section["minutes_to_close"] = _q(float(seconds_to_close) / 60.0)
        if not is_open:
            phase, rule_id = "closed", "schedule_closed"
        elif not entry_allowed:
            phase, rule_id = "pre_close", "entry_buffer_active"
        elif (
            seconds_since_open is not None
            and float(seconds_since_open) <= float(policy.session_first_hour_minutes) * 60.0
        ):
            phase, rule_id = "first_hour", "within_first_hour_after_open"
        elif (
            seconds_to_close is not None
            and float(seconds_to_close) <= float(policy.session_close_minutes) * 60.0
        ):
            phase, rule_id = "close", "within_close_window"
        else:
            phase, rule_id = "midday", "between_first_hour_and_close_window"
        section["available"] = True
        section["phase"] = phase
        section["rule_id"] = rule_id
    except (AttributeError, TypeError, ValueError):
        section["rule_id"] = "schedule_error"
    return section


def build_event_context(
    snapshot: Any,
    event: Any,
    *,
    policy: Optional[ContextCardPolicy] = None,
    schedule: Any = None,
) -> Dict[str, Any]:
    """Build the event-level sections shared by all candidates on this tick."""
    policy = policy or ContextCardPolicy()
    timestamp = _finite(getattr(event, "timestamp", None)) or _finite(
        getattr(snapshot, "event_timestamp", None)
    )
    if timestamp is None:
        timestamp = 0.0
    return {
        "location": _location_section(event),
        "auction_state": _auction_state_section(event, policy),
        "structure": _structure_section(snapshot, event),
        "volatility": _volatility_section(snapshot, event, policy),
        "session": _session_section(float(timestamp), schedule, policy),
    }


def build_context_card(
    snapshot: Any,
    event: Any,
    *,
    context: Optional[Mapping[str, Any]] = None,
    reading: Optional[str] = None,
    direction: Optional[str] = None,
    mode: str = "manual",
    model_opinion: Optional[Mapping[str, Any]] = None,
    policy: Optional[ContextCardPolicy] = None,
    schedule: Any = None,
) -> Dict[str, Any]:
    """Build one candidate's complete context card (JSON-safe dict)."""
    policy = policy or ContextCardPolicy()
    base = dict(context or build_event_context(snapshot, event, policy=policy, schedule=schedule))
    levels = _levels(event)
    atr7 = levels.get("atr_7")
    # ATR3 comes from the snapshot candle context when available; fall back to
    # the 3-candle range context already stored on the event.
    candle_context = getattr(snapshot, "candle_context", None)
    atr3 = _finite(getattr(candle_context, "atr_3", None)) if candle_context is not None else None
    if atr3 is None:
        atr3 = atr7
    range3 = None
    high3, low3 = levels.get("high_3"), levels.get("low_3")
    if high3 is not None and low3 is not None and high3 > low3:
        range3 = high3 - low3

    ticks = collect_source_ticks(
        getattr(snapshot, "source", None),
        trigger_time=_finite(getattr(event, "timestamp", None)),
    )
    side_code = 1 if str(direction or "").upper() == "CALL" else -1 if str(direction or "").upper() == "PUT" else None
    walk = summarize_tick_walk(
        ticks,
        trigger_time=_finite(getattr(event, "timestamp", None)) or 0.0,
        side=side_code,
        atr3=atr3,
        atr7=atr7,
        window_seconds=180.0,
    )
    walk["atr3_used"] = _q(atr3)
    walk["atr7_used"] = _q(atr7)
    walk["range3_used"] = _q(range3)

    path_section: Dict[str, Any] = {
        "available": False,
        "schema_version": PATH_MODEL_FEATURE_SCHEMA_VERSION,
        "path_ticks_used": 0,
        "path_context": {},
        "features": {},
    }
    try:
        path_info = path_context_from_source(
            snapshot.source,
            float(getattr(event, "timestamp", None) or 0.0),
            levels=getattr(event, "levels", None),
        )
        path_ticks = path_info.get("path_ticks") or []
        path_context = path_info.get("path_context") or {}
        if path_ticks:
            zone = _finite((getattr(event, "features", None) or {}).get("zone_3")) or 0.0
            model_features = build_model_features(
                path_ticks,
                side=side_code or 1,
                event_direction=int(getattr(event, "event_direction", 1) or 1),
                event_id=int(getattr(event, "event_id", 0) or 0),
                reading=str(reading or "rotation"),
                trigger_level=str(getattr(event, "trigger_level", "") or ""),
                zone_3=zone,
                atr3=float(path_context.get("atr3", 0.0) or 0.0),
                atr7=float(path_context.get("atr7", 0.0) or 0.0),
                range3=float(path_context.get("range3", 0.0) or 0.0),
            )
            path_section = {
                "available": True,
                "schema_version": PATH_MODEL_FEATURE_SCHEMA_VERSION,
                "path_ticks_used": len(path_ticks),
                "path_context": dict(path_context),
                "features": {
                    key: _q(value)
                    for key, value in model_features.items()
                    if not key.startswith(("event_id_", "reading_", "side_", "trigger_"))
                    and _q(value) is not None
                },
            }
    except (AttributeError, TypeError, ValueError):
        pass

    timestamp = _finite(getattr(event, "timestamp", None)) or 0.0
    event_id = int(getattr(event, "event_id", 0) or 0)
    candidate = {
        "timestamp": _q(timestamp),
        "asset": getattr(event, "asset", None),
        "event_id": event_id,
        "event_name": EVENT_TYPES.get(event_id, "unknown"),
        "event_direction": int(getattr(event, "event_direction", 0) or 0),
        "trigger_level": getattr(event, "trigger_level", None),
        "entry_price": _q(_finite(getattr(event, "price", None))),
        "reading": reading,
        "direction": direction,
        "mode": mode,
    }
    opinion = {
        "manual": None,
        "trained": None,
        "note": "input, not the decision",
    }
    if model_opinion:
        for key in ("manual", "trained"):
            if key in model_opinion:
                opinion[key] = model_opinion.get(key)
        if "note" in model_opinion:
            opinion["note"] = model_opinion.get("note")

    card = {
        "schema_version": CONTEXT_CARD_SCHEMA_VERSION,
        "policy_version": policy.version,
        "policy": policy.to_dict(),
        "candidate": candidate,
        "location": base["location"],
        "auction_state": base["auction_state"],
        "structure": base["structure"],
        "volatility": base["volatility"],
        "path": path_section,
        "tick_walk_180s": walk,
        "session": base["session"],
        "model_opinion": opinion,
    }
    missing_sections = [
        name
        for name in (
            "location",
            "auction_state",
            "structure",
            "volatility",
            "path",
            "tick_walk_180s",
            "session",
        )
        if not bool((card.get(name) or {}).get("available", False))
    ]
    card["missing_sections"] = missing_sections
    card["partial"] = bool(missing_sections)
    return _safe_json(card)


def context_card_feature_vector(card: Mapping[str, Any]) -> Dict[str, float]:
    """Flatten the causal card sections into numeric features for future models.

    This intentionally excludes candidate identity, model opinion, and future
    outcome fields.  Missing values are omitted rather than zero-filled.
    """
    features: Dict[str, float] = {}

    def put(name: str, value: Any) -> None:
        number = _finite(value)
        if number is not None:
            features[f"cc_{name}"] = float(number)

    def one_hot(prefix: str, value: Any, allowed: Sequence[str]) -> None:
        text = str(value)
        for item in allowed:
            features[f"cc_{prefix}_{item.replace('/', '_')}"] = 1.0 if text == item else 0.0

    location = card.get("location") or {}
    put("zone_3", location.get("zone_3"))
    put("outside_value_atr", location.get("outside_value_atr"))
    put("range_pos_8", location.get("range_pos_8"))
    for key, value in (location.get("distances_atr") or {}).items():
        put(key, value)

    auction = card.get("auction_state") or {}
    one_hot(
        "auction",
        auction.get("label"),
        ("balance", "probe", "acceptance", "rejection", "trend", "unclear"),
    )
    for key, value in (auction.get("evidence") or {}).items():
        put(f"auction_{key}", value)

    structure = card.get("structure") or {}
    one_hot(
        "structure",
        structure.get("short_term"),
        ("HH/HL", "LH/LL", "mixed", "unclear"),
    )
    one_hot(
        "breakout",
        structure.get("breakout_state"),
        ("none", "breaking_up", "breaking_down", "failed_up", "failed_down"),
    )
    features["cc_failed_breakout"] = 1.0 if structure.get("failed_breakout") else 0.0
    put("poc_migration_3v7", structure.get("poc_migration_3v7"))
    put("va_overlap_3v7", structure.get("va_overlap_3v7"))
    one_hour = structure.get("one_hour") or {}
    features["cc_one_hour_ready"] = 1.0 if one_hour.get("ready") else 0.0
    put("one_hour_break_direction", one_hour.get("break_direction"))

    volatility = card.get("volatility") or {}
    one_hot(
        "volatility",
        volatility.get("state"),
        ("dead", "active", "expanding", "contracting", "stable", "unclear"),
    )
    put("atr_7", volatility.get("atr_7"))
    put("atr_7_pct_price", volatility.get("atr_7_pct_price"))
    put("range_3_atr", volatility.get("range_3_atr"))
    put("recent_range_ratio", volatility.get("recent_range_ratio"))

    path = card.get("path") or {}
    features["cc_path_available"] = 1.0 if path.get("available") else 0.0
    for key, value in (path.get("features") or {}).items():
        put(f"path_{key}", value)

    walk = card.get("tick_walk_180s") or {}
    features["cc_walk_available"] = 1.0 if walk.get("available") else 0.0
    if walk.get("available"):
        put("walk_net_move_atr3", walk.get("net_move_atr3"))
        put("walk_range_position", walk.get("range_position"))
        put("walk_trend_persistence", walk.get("trend_persistence"))
        put("walk_final_30s_impulse_atr3", walk.get("final_30s_impulse_atr3"))
        put("walk_mfe_atr3", walk.get("max_favorable_excursion_atr3"))
        put("walk_mae_atr3", walk.get("max_adverse_excursion_atr3"))
        put("walk_tick_density_per_second", walk.get("tick_density_per_second"))
        if walk.get("against_side") is not None:
            features["cc_walk_against_side"] = 1.0 if walk.get("against_side") else 0.0
        if walk.get("aligned_with_side") is not None:
            features["cc_walk_aligned_with_side"] = 1.0 if walk.get("aligned_with_side") else 0.0

    session = card.get("session") or {}
    one_hot(
        "session",
        session.get("phase"),
        ("closed", "pre_close", "open", "first_hour", "midday", "close", "unknown"),
    )
    return features


def _fmt_num(value: Any, digits: int = 2) -> str:
    number = _finite(value)
    if number is None:
        return "n/a"
    return f"{number:+.{digits}f}"


def _fmt_plain(value: Any, digits: int = 2) -> str:
    number = _finite(value)
    if number is None:
        return "n/a"
    return f"{number:.{digits}f}"


def render_context_card_markdown(card: Mapping[str, Any]) -> str:
    """Render a compact human-readable Markdown card."""
    if not card:
        return "_No context card recorded for this candidate._"
    candidate = card.get("candidate") or {}
    location = card.get("location") or {}
    auction = card.get("auction_state") or {}
    structure = card.get("structure") or {}
    volatility = card.get("volatility") or {}
    walk = card.get("tick_walk_180s") or {}
    session = card.get("session") or {}
    opinion = card.get("model_opinion") or {}
    lines: List[str] = []
    lines.append(
        f"**Context card v{card.get('schema_version')}** (policy {card.get('policy_version')}) — "
        f"{candidate.get('asset')} {candidate.get('event_name')} "
        f"(#{candidate.get('event_id')}) {candidate.get('reading') or ''} "
        f"{candidate.get('direction') or ''} @ {candidate.get('trigger_level') or ''}"
    )
    lines.append("")
    lines.append(
        "| Section | Reading | Key metrics |"
    )
    lines.append("|---|---|---|")
    lines.append(
        f"| Location | {location.get('position_vs_value', 'n/a')} | "
        f"poc_dist_atr {_fmt_num((location.get('distances_atr') or {}).get('dist_poc_3_atr'))}, "
        f"vah_dist_atr {_fmt_num((location.get('distances_atr') or {}).get('dist_vah_3_atr'))}, "
        f"zone_3 {_fmt_plain(location.get('zone_3'))}, "
        f"range_pos_8 {_fmt_plain(location.get('range_pos_8'))} |"
    )
    lines.append(
        f"| Auction state | {auction.get('label', 'n/a')} ({auction.get('rule_id', '')}) | "
        f"{auction.get('explanation', '')} |"
    )
    lines.append(
        f"| Structure | {structure.get('short_term', 'n/a')} / {structure.get('breakout_state', 'n/a')} | "
        f"failed_breakout={structure.get('failed_breakout')}, "
        f"POC_mig {_fmt_num(structure.get('poc_migration_3v7'), 3)}, "
        f"VA_overlap {_fmt_plain(structure.get('va_overlap_3v7'), 3)} |"
    )
    lines.append(
        f"| Volatility | {volatility.get('state', 'n/a')} ({volatility.get('rule_id', '')}) | "
        f"ATR7 {_fmt_plain(volatility.get('atr_7'), 4)}, "
        f"ATR% {_fmt_plain(volatility.get('atr_7_pct_price'), 4)}, "
        f"range3/ATR {_fmt_plain(volatility.get('range_3_atr'), 3)}, "
        f"recent/prior {_fmt_plain(volatility.get('recent_range_ratio'), 3)} |"
    )
    if walk.get("available"):
        lines.append(
            f"| 180s walk | {walk.get('trend_label', 'n/a')} | "
            f"net {_fmt_num(walk.get('net_move_points'), 3)} pts "
            f"({_fmt_num(walk.get('net_move_atr3'))} ATR3), "
            f"range_pos {_fmt_plain(walk.get('range_position'), 3)}, "
            f"persist {_fmt_plain(walk.get('trend_persistence'), 3)}, "
            f"last30 {_fmt_num(walk.get('final_30s_impulse_points'), 3)}, "
            f"MFE/MAE {_fmt_num(walk.get('max_favorable_excursion_points'), 3)}/"
            f"{_fmt_num(walk.get('max_adverse_excursion_points'), 3)}, "
            f"ticks {walk.get('tick_count')} ({_fmt_plain(walk.get('tick_density_per_second'), 3)}/s), "
            f"aligned={walk.get('aligned_with_side')}, against={walk.get('against_side')} |"
        )
    else:
        lines.append(f"| 180s walk | unavailable | {walk.get('reason', 'n/a')} |")
    lines.append(
        f"| Session | {session.get('phase', 'n/a')} | "
        f"local {session.get('local') or 'n/a'}, "
        f"since_open {_fmt_plain(session.get('minutes_since_open'), 1)}m, "
        f"to_close {_fmt_plain(session.get('minutes_to_close'), 1)}m |"
    )
    manual = opinion.get("manual")
    trained = opinion.get("trained")
    if manual:
        lines.append(
            f"| Manual opinion | score {_fmt_plain(manual.get('score'), 4)} "
            f"(min {_fmt_plain(manual.get('min_score'), 4)}), "
            f"admitted={manual.get('admitted')}, reason={manual.get('reason')} | "
            f"calibrated={manual.get('calibrated')}, evidence={manual.get('evidence')} |"
        )
    if trained:
        lines.append(
            f"| Trained opinion | filter p {_fmt_plain(trained.get('filter_probability'), 4)} "
            f"(threshold {_fmt_plain(trained.get('filter_threshold'), 4)}), "
            f"direction p {_fmt_plain(trained.get('directional_probability'), 4)} | "
            f"EV {_fmt_num(trained.get('expected_value'), 4)}, "
            f"admitted={trained.get('admitted')}, reason={trained.get('reason')} |"
        )
    decision = card.get("playbook_decision")
    if isinstance(decision, Mapping) and decision:
        scorecard = decision.get("scorecard") or {}
        sizing = decision.get("sizing") or {}
        risk = decision.get("risk_expectancy") or {}
        lines.append("")
        lines.append(
            f"**Playbook decision:** `{decision.get('playbook_id') or 'none'}` "
            f"status={decision.get('status')} confidence={decision.get('confidence')} "
            f"decision={decision.get('decision')} eligible={decision.get('eligible')} "
            f"score={scorecard.get('total_score')}/{scorecard.get('min_total')} "
            f"reason={decision.get('reason')}"
        )
        if decision.get("vetoes"):
            lines.append(f"- Vetoes: {', '.join(str(v) for v in decision.get('vetoes') or [])}")
        if scorecard.get("axes"):
            axis_bits = [
                f"{axis_id}={int((axis_data or {}).get('score', 0))}/"
                f"{int((axis_data or {}).get('max_score', 0))}"
                for axis_id, axis_data in scorecard["axes"].items()
            ]
            lines.append("- Axis scores: " + ", ".join(axis_bits))
        if risk:
            lines.append(
                f"- Risk/expectancy: p={risk.get('probability_used')} "
                f"({risk.get('probability_source')}) edge={risk.get('edge')} "
                f"EV={risk.get('expected_value')} band={risk.get('probability_band')} "
                f"cap={risk.get('band_cap')} conviction={risk.get('conviction')}"
            )
        setup = decision.get("setup") or {}
        trigger = decision.get("trigger") or {}
        invalidation = decision.get("invalidation") or {}
        if setup or trigger or invalidation:
            lines.append(
                f"- Setup/trigger/invalidation: {setup.get('auction_state')} / "
                f"{trigger.get('trigger_level')} / {invalidation.get('text') or 'n/a'} "
                f"(clarity={invalidation.get('clarity')})"
            )
        if decision.get("investigate"):
            lines.append("- **Investigate:** manual/model strong disagreement flagged")
    if card.get("missing_sections"):
        lines.append("")
        lines.append(f"Missing/partial sections: {', '.join(card.get('missing_sections') or [])}")
    return "\n".join(lines)


def render_context_card_text(card: Mapping[str, Any]) -> str:
    """Plain-text renderer for terminal output."""
    return (
        render_context_card_markdown(card)
        .replace("**", "")
        .replace("|", " ")
    )


__all__ = [
    "CONTEXT_CARD_POLICY_VERSION",
    "CONTEXT_CARD_SCHEMA_VERSION",
    "ContextCardPolicy",
    "ManualContextGate",
    "build_context_card",
    "build_event_context",
    "collect_source_ticks",
    "context_card_feature_vector",
    "render_context_card_markdown",
    "render_context_card_text",
]
