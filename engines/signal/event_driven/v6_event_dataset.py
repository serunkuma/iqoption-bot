"""V6 event-level dataset builder.

Turns canonical event-ledger candidate rows into independent event rows with
grouped arms, broker-primary labels (tick-proxy labels where no broker trade is
linked), V6 causal features, splits, and a coverage/label-fidelity report.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from .v6_features import (
    V6_FEATURE_SCHEMA_VERSION,
    estimate_feature_coverage,
    extract_v6_features,
)
from .v6_labels import (
    LABEL_CONTRACT_VERSION,
    PROXY_LATENCY_SECONDS,
    TickStoreResolver,
    broker_net_return,
    evaluate_label_fidelity,
    normalize_broker_result,
    resolve_proxy_label,
)

DATASET_SCHEMA_VERSION = 1


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _iter_jsonl(path: Path):
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                yield row


def _finite(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        out = float(value)
        return out if math.isfinite(out) else None
    return None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_jsonl(path: Path, rows: Iterable[Mapping[str, Any]]) -> Tuple[int, str]:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    digest = hashlib.sha256()
    count = 0
    with tmp.open("w", encoding="utf-8", newline="\n") as handle:
        for row in rows:
            line = json.dumps(dict(row), separators=(",", ":"), sort_keys=True) + "\n"
            handle.write(line)
            digest.update(line.encode("utf-8"))
            count += 1
    os.replace(tmp, path)
    return count, digest.hexdigest()


def load_payout_rates(
    payout_root: Path | str,
    model_root: Path | str,
    *,
    default: float = 0.86,
) -> Dict[str, float]:
    """Resolve per-asset payout rates from payout logs, then model metadata."""

    rates: Dict[str, float] = {}
    payout_path = Path(payout_root)
    if payout_path.is_dir():
        for asset_dir in sorted(p for p in payout_path.iterdir() if p.is_dir()):
            counter: Counter = Counter()
            for path in sorted(asset_dir.glob("*.jsonl")):
                for row in _iter_jsonl(path):
                    try:
                        value = float(row.get("payout_rate"))
                    except (TypeError, ValueError):
                        continue
                    if 0 < value < 2:
                        counter[round(value, 4)] += 1
            if counter:
                rates[asset_dir.name] = float(counter.most_common(1)[0][0])
    model_path = Path(model_root)
    metadata_dir = model_path / "event_v5"
    if metadata_dir.is_dir():
        for path in sorted(metadata_dir.glob("*/v5/metadata.json")):
            payload = _read_json(path)
            asset = str(payload.get("asset") or path.parents[1].name)
            if asset in rates:
                continue
            value = payload.get("payout_rate")
            if isinstance(value, (int, float)) and 0 < float(value) < 2:
                rates[asset] = float(value)
    return rates


def load_broker_outcomes(runs_root: Path | str) -> Dict[str, Dict[str, Any]]:
    """Map candidate_id -> latest broker-settled trade outcome."""

    outcomes: Dict[str, Dict[str, Any]] = {}
    root = Path(runs_root)
    if not root.is_dir():
        return outcomes
    for run_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        trades_path = run_dir / "trades.jsonl"
        if not trades_path.is_file():
            continue
        latest: Dict[str, Dict[str, Any]] = {}
        for row in _iter_jsonl(trades_path):
            trade_id = str(row.get("trade_id") or "")
            if trade_id:
                latest[trade_id] = row
        for row in latest.values():
            outcome = normalize_broker_result(row.get("outcome"))
            if outcome is None:
                continue
            context = row.get("signal_context")
            candidate_id = (
                str(context.get("candidate_id") or "")
                if isinstance(context, Mapping)
                else ""
            )
            if not candidate_id:
                continue
            outcomes[candidate_id] = {
                "broker_outcome": outcome,
                "broker_profit": row.get("profit"),
                "broker_entry_price": row.get("entry_price"),
                "broker_exit_price": row.get("exit_price"),
                "broker_expiry": row.get("broker_expiry") or row.get("expiry_time"),
                "broker_created": row.get("broker_created"),
                "broker_option_id": row.get("broker_option_id"),
                "broker_trade_id": row.get("trade_id"),
                "broker_run_id": run_dir.name,
            }
    return outcomes


def _event_group_id(asset: str, timestamp: float, event_id: Any) -> str:
    raw = f"{asset}|{float(timestamp):.3f}|{event_id}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _family_id(event_id: Any, reading: str) -> str:
    return f"pb-e{event_id}-{reading or 'unknown'}"


def build_event_dataset(
    *,
    ledger_root: Path | str,
    tick_root: Path | str,
    runs_root: Path | str,
    payout_root: Path | str,
    model_root: Path | str,
    output_path: Path | str,
    report_path: Optional[Path | str] = None,
    latency_seconds: float = PROXY_LATENCY_SECONDS,
    max_tick_gap_seconds: float = 2.0,
    validation_day: Optional[str] = None,
    require_context_card: bool = True,
) -> Dict[str, Any]:
    """Build the event-level dataset and coverage/fidelity report."""

    ledger_path = Path(ledger_root)
    resolver = TickStoreResolver(tick_root, max_tick_gap_seconds=max_tick_gap_seconds)
    payouts = load_payout_rates(payout_root, model_root)
    broker = load_broker_outcomes(runs_root)

    groups: Dict[Tuple[str, float, Any], Dict[str, Any]] = {}
    stats = Counter()
    excluded = Counter()
    arm_seen: set = set()
    duplicate_arm_rows = 0
    source_dates: Counter = Counter()

    for source_dir in sorted(p for p in ledger_path.iterdir() if p.is_dir()):
        source_name = source_dir.name
        for run_dir in sorted(p for p in source_dir.iterdir() if p.is_dir()):
            candidates_path = run_dir / "candidates.jsonl"
            if not candidates_path.is_file():
                continue
            run_id = run_dir.name
            for row in _iter_jsonl(candidates_path):
                stats["candidate_rows"] += 1
                if require_context_card and not isinstance(row.get("context_card"), Mapping):
                    excluded["no_context_card"] += 1
                    continue
                asset = str(row.get("asset") or "")
                timestamp = _finite(row.get("timestamp"))
                event_id = row.get("event_id")
                direction_code = row.get("direction_code")
                entry_price = _finite(row.get("entry_price"))
                if (
                    not asset
                    or timestamp is None
                    or timestamp <= 0
                    or event_id is None
                    or direction_code not in (1, -1)
                    or entry_price is None
                    or entry_price <= 0
                ):
                    excluded["invalid_identity"] += 1
                    continue
                reading = str(row.get("reading") or "").strip().lower()
                direction = str(row.get("direction") or "").strip().upper()
                trigger_level = str(row.get("trigger_level") or "").strip().lower()
                candidate_id = str(row.get("candidate_id") or "")
                arm_key = (asset, round(float(timestamp), 3), event_id, reading, direction_code, trigger_level)
                if arm_key in arm_seen:
                    duplicate_arm_rows += 1
                    stats["duplicate_arm_rows"] += 1
                    continue
                arm_seen.add(arm_key)

                payout = float(payouts.get(asset, 0.86))
                features = extract_v6_features(row)
                proxy = resolve_proxy_label(
                    resolver,
                    asset=asset,
                    timestamp=timestamp,
                    entry_price=entry_price,
                    direction_code=direction_code,
                    latency_seconds=latency_seconds,
                    max_tick_gap_seconds=max_tick_gap_seconds,
                )
                broker_info = broker.get(candidate_id)
                broker_outcome = (
                    broker_info.get("broker_outcome") if broker_info else None
                )
                if broker_outcome in ("win", "loss", "draw"):
                    label_source = "broker"
                    outcome = broker_outcome
                    net_return = broker_net_return(outcome, payout)
                    label_price = (
                        broker_info.get("broker_exit_price")
                        if isinstance(broker_info, Mapping)
                        else None
                    )
                    label_timestamp = None
                    label_expiry = (
                        broker_info.get("broker_expiry")
                        if isinstance(broker_info, Mapping)
                        else None
                    )
                    label_method = "broker_settlement"
                    label_missing = False
                elif proxy.outcome in ("win", "loss", "draw"):
                    label_source = "tick_proxy"
                    outcome = proxy.outcome
                    net_return = broker_net_return(outcome, payout)
                    label_price = proxy.label_price
                    label_timestamp = proxy.label_timestamp
                    label_expiry = proxy.label_expiry
                    label_method = proxy.method
                    label_missing = False
                else:
                    label_source = "missing"
                    outcome = None
                    net_return = None
                    label_price = None
                    label_timestamp = None
                    label_expiry = proxy.label_expiry
                    label_method = proxy.method
                    label_missing = True
                if outcome in ("win", "loss", "draw"):
                    stats["labelled_arms"] += 1
                    if label_source == "broker":
                        stats["broker_labelled_arms"] += 1
                    else:
                        stats["proxy_labelled_arms"] += 1
                    stats[f"outcome_{outcome}"] += 1
                else:
                    excluded["unlabelled_arm"] += 1
                arm = {
                    "candidate_id": candidate_id,
                    "run_id": run_id,
                    "source": source_name,
                    "reading": reading,
                    "direction": direction,
                    "direction_code": int(direction_code),
                    "trigger_level": trigger_level,
                    "family_id": _family_id(event_id, reading),
                    "payout_rate": payout,
                    "entry_price": entry_price,
                    "pip_size": row.get("pip_size"),
                    "features": features,
                    "outcome": outcome,
                    "label_source": label_source,
                    "label_missing": label_missing,
                    "label_price": label_price,
                    "label_timestamp": label_timestamp,
                    "label_expiry": label_expiry,
                    "label_method": label_method,
                    "proxy_outcome": proxy.outcome,
                    "proxy_price": proxy.label_price,
                    "proxy_entry_price": proxy.entry_price,
                    "proxy_label_timestamp": proxy.label_timestamp,
                    "proxy_missing": proxy.missing,
                    "broker_outcome": broker_outcome,
                    "broker_entry_price": broker_info.get("broker_entry_price") if broker_info else None,
                    "broker_expiry": broker_info.get("broker_expiry") if broker_info else None,
                    "net_return": net_return,
                }
                group_key = (asset, round(float(timestamp), 3), event_id)
                group = groups.get(group_key)
                if group is None:
                    group = {
                        "event_group_id": _event_group_id(asset, float(timestamp), event_id),
                        "asset": asset,
                        "timestamp": float(timestamp),
                        "session_day": datetime.fromtimestamp(
                            float(timestamp), tz=timezone.utc
                        ).strftime("%Y-%m-%d"),
                        "event_id": event_id,
                        "run_ids": [],
                        "arms": [],
                    }
                    groups[group_key] = group
                    source_dates[
                        (
                            asset,
                            group["session_day"],
                            source_name,
                        )
                    ] += 1
                if run_id not in group["run_ids"]:
                    group["run_ids"].append(run_id)
                group["arms"].append(arm)

    # Split policy: the latest session day is validation; earlier days
    # discovery. If only one day exists for the whole dataset, use chronological
    # last-30% within-day split and mark it as within_day.
    days = sorted({group["session_day"] for group in groups.values()})
    within_day_split = False
    cutoff_timestamp: Optional[float] = None
    if validation_day is not None:
        val_day = str(validation_day)
        split_kind = "day"
    elif len(days) >= 2:
        val_day = days[-1]
        split_kind = "day"
    else:
        val_day = days[-1] if days else None
        split_kind = "within_day"
        within_day_split = True
        timestamps = sorted(group["timestamp"] for group in groups.values())
        cutoff_timestamp = timestamps[int(len(timestamps) * 0.7)] if timestamps else 0.0

    event_rows: List[Dict[str, Any]] = []
    coverage: Dict[str, Counter] = defaultdict(Counter)
    for group in sorted(
        groups.values(), key=lambda g: (g["timestamp"], g["asset"], g["event_id"])
    ):
        if within_day_split:
            split = (
                "validation"
                if group["timestamp"] >= (cutoff_timestamp or 0.0)
                else "discovery"
            )
        else:
            split = "validation" if group["session_day"] == val_day else "discovery"
        arms = sorted(
            group["arms"],
            key=lambda a: (a["reading"], a["direction_code"], a["trigger_level"], a["candidate_id"]),
        )
        event_rows.append(
            {
                "dataset_schema_version": DATASET_SCHEMA_VERSION,
                "feature_schema_version": V6_FEATURE_SCHEMA_VERSION,
                "label_contract_version": LABEL_CONTRACT_VERSION,
                "event_group_id": group["event_group_id"],
                "asset": group["asset"],
                "timestamp": group["timestamp"],
                "session_day": group["session_day"],
                "event_id": group["event_id"],
                "split": split,
                "run_ids": group["run_ids"],
                "arms": arms,
            }
        )
        arm_outcomes = [a["outcome"] for a in arms if a["outcome"]]
        coverage[group["asset"]]["events"] += 1
        coverage[group["asset"]][f"split_{split}_events"] += 1
        coverage[group["asset"]]["arms"] += len(arms)
        for outcome in arm_outcomes:
            coverage[group["asset"]][f"outcome_{outcome}"] += 1
        coverage[group["asset"]][f"day_{group['session_day']}"] += 1

    # Feature coverage and fidelity report over the built rows.
    feature_rows: List[Mapping[str, Optional[float]]] = []
    traded_links: List[Dict[str, Any]] = []
    for event in event_rows:
        for arm in event["arms"]:
            feature_rows.append(arm["features"])
            if arm.get("broker_outcome"):
                traded_links.append(
                    {
                        "asset": event["asset"],
                        "timestamp": event["timestamp"],
                        "entry_price": arm["entry_price"],
                        "direction_code": arm["direction_code"],
                        "broker_outcome": arm["broker_outcome"],
                        "broker_entry_price": arm.get("broker_entry_price"),
                        "broker_expiry": arm.get("broker_expiry"),
                    }
                )
    label_fidelity = evaluate_label_fidelity(
        traded_links,
        resolver,
        latency_seconds=latency_seconds,
        max_tick_gap_seconds=max_tick_gap_seconds,
    )
    feature_coverage = estimate_feature_coverage(feature_rows)
    row_count, dataset_sha = _write_jsonl(Path(output_path), event_rows)
    report = {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "dataset_path": str(output_path),
        "dataset_sha256": dataset_sha,
        "dataset_rows": row_count,
        "dataset_schema_version": DATASET_SCHEMA_VERSION,
        "feature_schema_version": V6_FEATURE_SCHEMA_VERSION,
        "label_contract_version": LABEL_CONTRACT_VERSION,
        "split": {
            "kind": split_kind,
            "validation_day": val_day,
            "validation_start_timestamp": cutoff_timestamp,
            "days": days,
        },
        "totals": {
            "events": len(event_rows),
            "arms": sum(len(e["arms"]) for e in event_rows),
            "labelled_arms": stats.get("labelled_arms", 0),
            "broker_labelled_arms": stats.get("broker_labelled_arms", 0),
            "proxy_labelled_arms": stats.get("proxy_labelled_arms", 0),
            "missing_label_arms": excluded.get("unlabelled_arm", 0),
            "duplicate_arm_rows_deduped": duplicate_arm_rows,
            "candidate_rows": stats.get("candidate_rows", 0),
        },
        "excluded": dict(excluded),
        "coverage_by_asset": {asset: dict(counter) for asset, counter in sorted(coverage.items())},
        "source_dates": [
            {"asset": key[0], "day": key[1], "source": key[2], "events": value}
            for key, value in sorted(source_dates.items())
        ],
        "payout_rates": payouts,
        "label_fidelity": label_fidelity,
        "feature_count": len(feature_coverage),
        "feature_coverage": feature_coverage,
        "feature_blocks": {
            block: sum(1 for item in feature_coverage.values() if item["block"] == block)
            for block in sorted({item["block"] for item in feature_coverage.values()})
        },
    }
    if report_path is not None:
        rp = Path(report_path)
        rp.parent.mkdir(parents=True, exist_ok=True)
        tmp = rp.with_name(rp.name + ".tmp")
        tmp.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, rp)
    return report


__all__ = [
    "DATASET_SCHEMA_VERSION",
    "build_event_dataset",
    "load_broker_outcomes",
    "load_payout_rates",
]
