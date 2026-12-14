"""Causal activity regimes for the event-driven package.

The regime layer changes the decision gates per market-activity bucket instead
of training a separate directional model. The activity value is read from the
event feature vector, so the same value is available offline and at runtime.

Regime keys are ``quiet``, ``normal`` and ``active``. When the training data
contains enough weekend and weekday rows, the package may also carry
``weekend:quiet`` style keys. The runtime falls back from a weekend key to the
matching activity key, and from a missing key to the global package profile.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Iterable, Mapping, Optional, Sequence, Tuple

REGIME_SCHEMA_VERSION = 1
ACTIVITY_FEATURE = "atr_7_pct_price"
ACTIVITY_BUCKETS: Tuple[str, ...] = ("quiet", "normal", "active")
WEEKEND_PREFIX = "weekend:"
DEFAULT_ACTIVITY_QUANTILES: Tuple[float, float] = (0.33, 0.67)


def _finite(value: object) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def quantile(values: Sequence[float], fraction: float) -> Optional[float]:
    """Linear-interpolated quantile without a numpy dependency."""

    if not values:
        return None
    ordered = sorted(float(value) for value in values if math.isfinite(float(value)))
    if not ordered:
        return None
    if len(ordered) == 1:
        return ordered[0]
    position = min(max(float(fraction), 0.0), 1.0) * (len(ordered) - 1)
    lower = int(math.floor(position))
    upper = int(math.ceil(position))
    if lower == upper:
        return ordered[lower]
    weight = position - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight


def activity_thresholds(
    values: Iterable[object],
    quantiles: Tuple[float, float] = DEFAULT_ACTIVITY_QUANTILES,
) -> Optional[Tuple[float, float]]:
    """Return ``(low, high)`` cut points, or None when the data cannot split."""

    finite = [
        number
        for number in (_finite(value) for value in values)
        if number is not None
    ]
    if len(finite) < 2:
        return None
    low = quantile(finite, quantiles[0])
    high = quantile(finite, quantiles[1])
    if low is None or high is None or not math.isfinite(low) or not math.isfinite(high):
        return None
    if high <= low:
        return None
    return float(low), float(high)


def activity_bucket(
    value: object, thresholds: Tuple[float, float]
) -> Optional[str]:
    number = _finite(value)
    if number is None:
        return None
    low, high = thresholds
    if number < low:
        return "quiet"
    if number < high:
        return "normal"
    return "active"


def is_weekend(timestamp: object) -> bool:
    number = _finite(timestamp)
    if number is None:
        return False
    moment = datetime.fromtimestamp(float(number), tz=timezone.utc)
    return moment.weekday() >= 5


def regime_key(
    timestamp: object,
    value: object,
    thresholds: Tuple[float, float],
    *,
    weekend_enabled: bool,
    available_keys: Iterable[str],
) -> Optional[str]:
    bucket = activity_bucket(value, thresholds)
    if bucket is None:
        return None
    available = set(available_keys)
    if weekend_enabled and is_weekend(timestamp):
        weekend_key = f"{WEEKEND_PREFIX}{bucket}"
        if weekend_key in available:
            return weekend_key
    if bucket in available:
        return bucket
    return None


def _validate_profile(profile: Mapping[str, object], key: str) -> None:
    if not isinstance(profile, Mapping):
        raise ValueError(f"regime profile {key!r} must be a mapping")
    for field in ("dead_band", "filter_threshold"):
        value = profile.get(field)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"regime profile {key!r} has no numeric {field}")
        if not math.isfinite(float(value)):
            raise ValueError(f"regime profile {key!r} has a non-finite {field}")
    if "enabled" in profile and not isinstance(profile["enabled"], bool):
        raise ValueError(f"regime profile {key!r} enabled must be a boolean")
    policy = profile.get("location_policy")
    if policy is not None and not isinstance(policy, Mapping):
        raise ValueError(f"regime profile {key!r} location_policy must be a mapping")


def validate_regime_document(document: object) -> None:
    if document is None:
        return
    if not isinstance(document, Mapping):
        raise ValueError("regime_profiles must be a mapping")
    if document.get("schema_version") != REGIME_SCHEMA_VERSION:
        raise ValueError("regime_profiles schema is incompatible")
    if document.get("enabled") is False:
        return
    thresholds = document.get("thresholds")
    if (
        not isinstance(thresholds, Mapping)
        or _finite(thresholds.get("low")) is None
        or _finite(thresholds.get("high")) is None
        or float(thresholds["high"]) <= float(thresholds["low"])
    ):
        raise ValueError("regime_profiles thresholds are invalid")
    if str(document.get("activity_feature")) != ACTIVITY_FEATURE:
        raise ValueError("regime_profiles activity feature is unsupported")
    profiles = document.get("profiles")
    if not isinstance(profiles, Mapping):
        raise ValueError("regime_profiles profiles must be a mapping")
    for key, profile in profiles.items():
        if key not in ACTIVITY_BUCKETS and not (
            key.startswith(WEEKEND_PREFIX)
            and key[len(WEEKEND_PREFIX) :] in ACTIVITY_BUCKETS
        ):
            raise ValueError(f"unknown regime profile key {key!r}")
        _validate_profile(profile, key)


def thresholds_from_document(
    document: Optional[Mapping[str, object]]
) -> Optional[Tuple[float, float]]:
    if not document or document.get("enabled") is False:
        return None
    thresholds = document.get("thresholds") if isinstance(document, Mapping) else None
    if not isinstance(thresholds, Mapping):
        return None
    low = _finite(thresholds.get("low"))
    high = _finite(thresholds.get("high"))
    if low is None or high is None or high <= low:
        return None
    return low, high


def profile_for(
    document: Optional[Mapping[str, object]],
    timestamp: object,
    features: Mapping[str, object],
) -> Tuple[Optional[str], Optional[Mapping[str, object]]]:
    """Return the selected regime key and profile, or ``(None, None)``."""

    if not document or document.get("enabled") is False:
        return None, None
    thresholds = thresholds_from_document(document)
    if thresholds is None:
        return None, None
    profiles = document.get("profiles")
    if not isinstance(profiles, Mapping) or not profiles:
        return None, None
    value = features.get(str(document.get("activity_feature", ACTIVITY_FEATURE)))
    key = regime_key(
        timestamp,
        value,
        thresholds,
        weekend_enabled=bool(document.get("weekend_enabled", False)),
        available_keys=profiles.keys(),
    )
    if key is None:
        return None, None
    profile = profiles.get(key)
    if not isinstance(profile, Mapping):
        return None, None
    return key, profile


__all__ = [
    "ACTIVITY_BUCKETS",
    "ACTIVITY_FEATURE",
    "DEFAULT_ACTIVITY_QUANTILES",
    "REGIME_SCHEMA_VERSION",
    "WEEKEND_PREFIX",
    "activity_bucket",
    "activity_thresholds",
    "is_weekend",
    "profile_for",
    "quantile",
    "regime_key",
    "thresholds_from_document",
    "validate_regime_document",
]
