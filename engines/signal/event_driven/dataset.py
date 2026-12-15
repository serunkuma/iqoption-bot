"""Append-only JSONL storage and validation for auction event datasets."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Dict, Iterator, Mapping, Optional, Sequence

from .feature_schema import (
    EVENT_TYPES,
    FEATURE_NAMES,
    FEATURE_SCHEMA_VERSION,
    EventSnapshot,
    validate_market_feature_values,
)
from .filter_features import (
    CORE_READINESS,
    FILTER_FEATURES,
    FILTER_FEATURE_SCHEMA_VERSION,
    PROXY_FILTER_FEATURES,
    READINESS_STATES,
    FilterFeatureResult,
)
from .labels import EXPIRY_SECONDS, ForwardLabels

DATASET_SCHEMA_VERSION = 7
SUPPORTED_FILTER_FEATURE_SCHEMAS = (FILTER_FEATURE_SCHEMA_VERSION,)


def event_training_record(
    event: EventSnapshot,
    pip_size: float,
    labels: ForwardLabels,
    *,
    filter_result: FilterFeatureResult,
    provenance: Optional[Mapping[str, object]] = None,
    decision: Optional[Mapping[str, object]] = None,
    path_ticks: Optional[Sequence[Mapping[str, object]]] = None,
    path_context: Optional[Mapping[str, object]] = None,
) -> Dict[str, object]:
    if not math.isfinite(pip_size) or pip_size <= 0:
        raise ValueError("Pip size must be finite and positive")
    if not labels.delta_pips_by_expiry:
        raise ValueError("At least one valid forward expiry label is required")
    if filter_result.schema_version != FILTER_FEATURE_SCHEMA_VERSION:
        raise ValueError("Filter feature schema version is incompatible")
    return {
        "dataset_schema_version": DATASET_SCHEMA_VERSION,
        "feature_schema_version": event.feature_schema_version,
        "asset": event.asset,
        "timestamp": event.timestamp,
        "event_price": event.price,
        "pip_size": pip_size,
        "event_id": event.event_id,
        "event_direction": event.event_direction,
        "trigger_level": event.trigger_level,
        "features": dict(event.features),
        "available_features": sorted(event.available_features),
        "levels": dict(event.levels),
        "filter_feature_schema_version": filter_result.schema_version,
        "filter_readiness": filter_result.readiness,
        "filter_features": {
            name: float(value) for name, value in filter_result.features.items()
        },
        "filter_available_features": sorted(filter_result.available_features),
        "path_ticks": [dict(tick) for tick in (path_ticks or [])],
        "path_context": dict(path_context or {}),
        "decision": dict(decision) if decision is not None else None,
        "delta_pips_by_expiry": {
            str(expiry): delta
            for expiry, delta in labels.delta_pips_by_expiry.items()
        },
        "max_tick_delay_seconds": labels.max_tick_delay_seconds,
        "entry_delay_seconds": labels.entry_delay_seconds,
        "entry_price": labels.entry_price,
        "entry_timestamp": labels.entry_timestamp,
        "label_timestamp_by_expiry": {
            str(expiry): timestamp
            for expiry, timestamp in labels.label_timestamp_by_expiry.items()
        },
        "missing_expiries": list(labels.missing_expiries),
        "provenance": (
            dict(provenance)
            if provenance is not None
            else {"source": "event_replay"}
        ),
    }


def append_training_record(path: Path, record: Mapping[str, object]) -> None:
    validate_training_record(record)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as output:
        output.write(json.dumps(record, separators=(",", ":"), allow_nan=False))
        output.write("\n")


def read_training_records(path: Path) -> Iterator[Dict[str, object]]:
    with path.open("r", encoding="utf-8") as source:
        for line_number, line in enumerate(source, start=1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
                validate_training_record(record)
            except (json.JSONDecodeError, TypeError, ValueError) as exc:
                raise ValueError(
                    f"Invalid event training record at line {line_number}: {exc}"
                ) from exc
            yield record


def validate_training_record(record: Mapping[str, object]) -> None:
    if not isinstance(record, Mapping):
        raise ValueError("Training record must be a mapping")
    if record.get("dataset_schema_version") != DATASET_SCHEMA_VERSION:
        raise ValueError(
            "Unsupported training dataset schema version; rebuild at schema "
            f"{DATASET_SCHEMA_VERSION} with 60-second labels, path features, "
            "and the filter feature block"
        )
    if record.get("feature_schema_version") != FEATURE_SCHEMA_VERSION:
        raise ValueError("Incompatible feature schema version")
    if not isinstance(record.get("asset"), str) or not record["asset"]:
        raise ValueError("Training record asset is required")
    for field in ("timestamp", "event_price", "pip_size"):
        value = record.get(field)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError(f"Training record {field} must be finite and numeric")
    if record["event_price"] <= 0 or record["pip_size"] <= 0:
        raise ValueError("Training record event price and pip size must be positive")

    event_id = record.get("event_id")
    if type(event_id) is not int or event_id not in EVENT_TYPES:
        raise ValueError("Training record has an unknown event id")
    direction = record.get("event_direction")
    if type(direction) is not int or direction not in (-1, 1):
        raise ValueError("Training record event direction must be -1 or 1")
    if not isinstance(record.get("trigger_level"), str) or not record["trigger_level"]:
        raise ValueError("Training record trigger level is required")

    features = record.get("features")
    if not isinstance(features, Mapping):
        raise ValueError("Training record features must be a mapping")
    validate_market_feature_values(features)
    available = record.get("available_features")
    if (
        not isinstance(available, list)
        or any(not isinstance(name, str) for name in available)
        or len(set(available)) != len(available)
        or set(available) != set(features)
    ):
        raise ValueError(
            "Training record available features must match its value vector"
        )

    if record.get("filter_feature_schema_version") not in SUPPORTED_FILTER_FEATURE_SCHEMAS:
        raise ValueError("Incompatible filter feature schema version")
    readiness = record.get("filter_readiness")
    if readiness not in READINESS_STATES:
        raise ValueError("Training record has an invalid filter readiness state")
    filter_features = record.get("filter_features")
    if not isinstance(filter_features, Mapping) or not filter_features:
        raise ValueError("Training record filter features must be a non-empty mapping")
    unknown_filter = set(filter_features) - set(FILTER_FEATURES)
    if unknown_filter:
        raise ValueError(
            f"Training record has unknown filter features: {sorted(unknown_filter)}"
        )
    for name, value in filter_features.items():
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
        ):
            raise ValueError(f"Filter feature {name!r} must be finite numeric")
    filter_available = record.get("filter_available_features")
    if (
        not isinstance(filter_available, list)
        or any(not isinstance(name, str) for name in filter_available)
        or len(set(filter_available)) != len(filter_available)
        or set(filter_available) != set(filter_features)
    ):
        raise ValueError(
            "Training record filter availability must match its filter values"
        )
    if readiness == CORE_READINESS and any(
        name in filter_features for name in PROXY_FILTER_FEATURES
    ):
        raise ValueError("Core filter readiness cannot include proxy features")

    levels = record.get("levels")
    if levels is not None:
        if not isinstance(levels, Mapping):
            raise ValueError("Training record levels must be a mapping")
        for name, value in levels.items():
            if (
                not isinstance(name, str)
                or isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
            ):
                raise ValueError("Training record levels must be finite numeric")

    path_ticks = record.get("path_ticks")
    if not isinstance(path_ticks, list) or len(path_ticks) > 5:
        raise ValueError("Training record path_ticks must be a list of at most 5 ticks")
    previous_tick_time = None
    for raw_tick in path_ticks:
        if not isinstance(raw_tick, Mapping):
            raise ValueError("Each path tick must be a mapping")
        tick_time = raw_tick.get("timestamp")
        tick_price = raw_tick.get("price")
        if (
            isinstance(tick_time, bool)
            or not isinstance(tick_time, (int, float))
            or not math.isfinite(float(tick_time))
            or isinstance(tick_price, bool)
            or not isinstance(tick_price, (int, float))
            or not math.isfinite(float(tick_price))
            or float(tick_price) <= 0
        ):
            raise ValueError("Path tick timestamp and price must be finite positive numbers")
        if float(tick_time) >= float(record["timestamp"]):
            raise ValueError("Path ticks must be strictly before the event timestamp")
        if previous_tick_time is not None and float(tick_time) < previous_tick_time:
            raise ValueError("Path tick timestamps must not move backwards")
        previous_tick_time = float(tick_time)
    path_context = record.get("path_context")
    if not isinstance(path_context, Mapping):
        raise ValueError("Training record path_context must be a mapping")
    for field in ("atr3", "atr7", "range3"):
        value = path_context.get(field)
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
            or float(value) <= 0
        ):
            raise ValueError(f"Training record path_context.{field} must be positive")

    decision = record.get("decision")
    if decision is not None and not isinstance(decision, Mapping):
        raise ValueError("Training record decision must be a mapping or null")

    delay = record.get("max_tick_delay_seconds")
    if isinstance(delay, bool) or not isinstance(delay, (int, float)) or not math.isfinite(delay) or delay < 0:
        raise ValueError("Training record maximum tick delay must be finite and non-negative")

    provenance = record.get("provenance")
    if (
        not isinstance(provenance, Mapping)
        or not isinstance(provenance.get("source"), str)
        or not provenance["source"]
    ):
        raise ValueError("Training record provenance must identify its source")
    if provenance["source"] == "backtest":
        for field in ("run_id", "settings_sha256"):
            if not isinstance(provenance.get(field), str) or not provenance[field]:
                raise ValueError(f"Backtest provenance requires {field}")

    labels = record.get("delta_pips_by_expiry")
    if not isinstance(labels, Mapping) or not labels:
        raise ValueError("Training record must contain at least one expiry label")
    for raw_expiry, value in labels.items():
        try:
            expiry = int(raw_expiry)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid expiry label key: {raw_expiry!r}") from exc
        if expiry not in EXPIRY_SECONDS:
            raise ValueError(f"Unsupported expiry label: {expiry}")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError(f"Label for expiry {expiry} must be finite and numeric")
    label_timestamps = record.get("label_timestamp_by_expiry")
    if not isinstance(label_timestamps, Mapping) or set(label_timestamps) != set(labels):
        raise ValueError("Every price-delta label must have one matching label timestamp")
    missing = record.get("missing_expiries")
    if (
        not isinstance(missing, list)
        or any(type(value) is not int or value not in EXPIRY_SECONDS for value in missing)
        or len(set(missing)) != len(missing)
        or set(missing) & {int(expiry) for expiry in labels}
    ):
        raise ValueError("Training record has invalid or duplicate missing expiry labels")
    if {int(expiry) for expiry in labels} | set(missing) != set(EXPIRY_SECONDS):
        raise ValueError(
            "Labeled and missing expiries must account for the fixed event horizon"
        )
    event_time = float(record["timestamp"])
    entry_delay = record.get("entry_delay_seconds")
    entry_price = record.get("entry_price")
    entry_timestamp = record.get("entry_timestamp")
    if (
        isinstance(entry_delay, bool)
        or not isinstance(entry_delay, (int, float))
        or not math.isfinite(float(entry_delay))
        or float(entry_delay) < 0
    ):
        raise ValueError("Training record entry delay must be finite and non-negative")
    if (
        isinstance(entry_price, bool)
        or not isinstance(entry_price, (int, float))
        or not math.isfinite(float(entry_price))
        or float(entry_price) <= 0
    ):
        raise ValueError("Training record entry price must be finite and positive")
    if (
        isinstance(entry_timestamp, bool)
        or not isinstance(entry_timestamp, (int, float))
        or not math.isfinite(float(entry_timestamp))
        or float(entry_timestamp) < event_time
    ):
        raise ValueError(
            "Training record entry timestamp must be finite and no earlier than the event"
        )
    entry_time = float(entry_timestamp)
    for raw_expiry in labels:
        expiry = int(raw_expiry)
        label_timestamp = label_timestamps[raw_expiry]
        if (
            isinstance(label_timestamp, bool)
            or not isinstance(label_timestamp, (int, float))
            or not math.isfinite(label_timestamp)
            or label_timestamp < entry_time + expiry
            or label_timestamp > entry_time + expiry + float(delay)
        ):
            raise ValueError(f"Label timestamp for expiry {expiry} violates the forward-label rule")

    if set(features) - set(FEATURE_NAMES):
        raise ValueError("Training record contains values outside the event schema")
