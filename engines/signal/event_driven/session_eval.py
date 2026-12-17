"""Score a frozen event package on datasets and simulate placement."""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from .contract import EVENT_EXPIRY_SECONDS
from .package_inference import TrainedPackageEngine
from .reentry import CHAIN_NONE, ReentryPolicy, canonical_chain_name

EXPIRY_KEY = str(EVENT_EXPIRY_SECONDS)

HOUR_BUCKETS: Tuple[Tuple[str, int, int], ...] = (
    ("asia", 0, 7),
    ("london", 7, 12),
    ("overlap", 12, 16),
    ("us", 16, 21),
    ("late", 21, 24),
)


def hour_bucket(timestamp: float) -> str:
    hour = datetime.fromtimestamp(float(timestamp), tz=timezone.utc).hour
    for name, start, end in HOUR_BUCKETS:
        if start <= hour < end:
            return name
    return "late"


def day_label(timestamp: float) -> str:
    return datetime.fromtimestamp(float(timestamp), tz=timezone.utc).strftime(
        "%Y-%m-%d"
    )


def _wilson(wins: int, n: int, z: float = 1.96) -> Tuple[Optional[float], Optional[float]]:
    if n <= 0:
        return None, None
    p = wins / n
    denominator = 1.0 + z * z / n
    center = (p + z * z / (2 * n)) / denominator
    margin = (
        z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n) / denominator
    )
    return max(0.0, center - margin), min(1.0, center + margin)


def _segment(records: Sequence[Mapping[str, object]], payout: float) -> Dict[str, object]:
    from sklearn.metrics import roc_auc_score

    candidates = [r for r in records]
    passed = [r for r in candidates if r["passed"]]
    wins = [1.0 if r["win"] else 0.0 for r in passed]
    base = [1.0 if r["win"] else 0.0 for r in candidates]
    win_rate = sum(wins) / len(wins) if wins else None
    base_rate = sum(base) / len(base) if base else None
    auc = None
    if len(set(int(r["win"]) for r in candidates)) > 1:
        try:
            auc = float(
                roc_auc_score(
                    [1 if r["win"] else 0 for r in candidates],
                    [float(r["probability"]) for r in candidates],
                )
            )
        except ValueError:
            auc = None
    ev = (
        None
        if win_rate is None
        else round(win_rate * payout - (1.0 - win_rate), 6)
    )
    return {
        "test_rows": len(candidates),
        "directional_candidates": len(candidates),
        "filter_passed": len(passed),
        "filter_coverage": (len(passed) / len(candidates)) if candidates else 0.0,
        "filter_win_rate": win_rate,
        "base_win_rate": base_rate,
        "filter_win_lift": (
            None if win_rate is None or base_rate is None else win_rate - base_rate
        ),
        "expected_value": ev,
        "payout_rate": payout,
        "filter_auc": auc,
        "regime_disabled": 0,
    }


def _group(records: Sequence[Mapping[str, object]], key: str) -> Dict[str, list]:
    buckets: Dict[str, list] = {}
    for record in records:
        buckets.setdefault(str(record[key]), []).append(record)
    return buckets


def evaluate_package(
    artifact_path: Path,
    dataset_paths: Sequence[Path],
    *,
    assets: Optional[Sequence[str]] = None,
    tie_rule: Optional[str] = None,
    payout_rate: Optional[float] = None,
    cooldown_seconds: float = 60.0,
    simulate: bool = False,
    reentry_chain: Optional[str] = None,
) -> Dict[str, object]:
    """Score a frozen package on datasets; optionally simulate placement."""

    import numpy as np

    from . import package_training as training

    chain_name = canonical_chain_name(reentry_chain)
    artifact_path = Path(artifact_path)
    metadata = json.loads(
        (artifact_path / "metadata.json").read_text(encoding="utf-8")
    )
    if metadata.get("artifact_schema_version") == 8:
        return _evaluate_v5_package(
            artifact_path,
            dataset_paths,
            metadata=metadata,
            assets=assets,
            payout_rate=payout_rate,
            cooldown_seconds=cooldown_seconds,
            simulate=simulate,
            reentry_chain=reentry_chain,
        )
    engine = TrainedPackageEngine(artifact_path, str((assets or metadata.get("assets") or [""])[0]))
    allowed = list(assets) if assets else list(metadata.get("assets") or [])
    payout = (
        float(payout_rate)
        if payout_rate is not None
        else float(metadata.get("filter", {}).get("payout_rate", 0.86))
    )
    records = training._load_records(list(dataset_paths), allowed)
    usable = [row for row in records if EXPIRY_KEY in row["delta_pips_by_expiry"]]
    usable.sort(key=lambda row: float(row["timestamp"]))
    if not usable:
        raise ValueError("No 60-second rows to evaluate")
    deltas = [
        float(row["delta_pips_by_expiry"][EXPIRY_KEY]) for row in usable
    ]
    candidates = training._build_candidates(
        usable,
        deltas,
        tie_rule or "push",
        candidate_policy=engine.candidate_policy,
    )
    non_tie = [index for index, c in enumerate(candidates) if not c.is_tie]
    if not non_tie:
        raise ValueError("No non-tie candidates to evaluate")
    matrix = training._direction_matrix_with_medians(
        usable,
        candidates,
        non_tie,
        engine.direction_medians,
        engine.asset_columns,
        np,
    )
    direction_probability = engine.directional_model.predict_proba(matrix)[:, 1]
    meta = training._build_meta_rows(
        {index: float(value) for index, value in zip(non_tie, direction_probability)},
        candidates,
        usable,
    )
    if not meta:
        raise ValueError("No candidate rows to evaluate")
    filter_matrix = training._filter_matrix(
        meta, engine.filter_medians, engine.asset_columns, np
    )
    raw_scores = engine.filter_model.predict_proba(filter_matrix)[:, 1]
    calibrated = np.interp(
        raw_scores,
        np.asarray(engine.calibration_x, dtype=float),
        np.asarray(engine.calibration_y, dtype=float),
    )
    threshold = float(engine.filter_threshold)
    rows: List[Dict[str, object]] = []
    for row, candidate, raw, probability in zip(meta, meta, raw_scores, calibrated):
        probability = float(probability)
        rows.append(
            {
                "timestamp": float(row.timestamp),
                "asset": str(row.asset),
                "day": day_label(float(row.timestamp)),
                "hour_bucket": hour_bucket(float(row.timestamp)),
                "event_id": int(row.event_id),
                "trigger_level": str(row.trigger_level),
                "reading": str(row.reading),
                "side": int(row.side),
                "win": bool(row.win),
                "p_dir": float(row.up_score),
                "raw_score": float(raw),
                "probability": probability,
                "threshold": threshold,
                "passed": probability >= threshold,
            }
        )
    rows.sort(key=lambda item: float(item["timestamp"]))
    overall = _segment(rows, payout)
    payload: Dict[str, object] = {
        "artifact": str(artifact_path),
        "version": metadata.get("version"),
        "artifact_schema_version": metadata.get("artifact_schema_version"),
        "candidate_policy": engine.candidate_policy,
        "reentry_chain": chain_name,
        "assets": allowed,
        "tie_rule": tie_rule or "push",
        "payout_rate": payout,
        "dead_band": 0.0,
        "filter_threshold": threshold,
        "candidates": len(rows),
        "sessions": sorted({str(r["asset"]) for r in rows}),
        "overall": overall,
        "by_asset": {
            key: _segment(group, payout)
            for key, group in sorted(_group(rows, "asset").items())
        },
        "by_day": {
            key: _segment(group, payout)
            for key, group in sorted(_group(rows, "day").items())
        },
        "by_hour_bucket": {
            key: _segment(group, payout)
            for key, group in sorted(_group(rows, "hour_bucket").items())
        },
        "by_event_id": {
            key: _segment(group, payout)
            for key, group in sorted(_group(rows, "event_id").items())
        },
        "by_trigger_level": {
            key: _segment(group, payout)
            for key, group in sorted(_group(rows, "trigger_level").items())
        },
        "by_reading": {
            key: _segment(group, payout)
            for key, group in sorted(_group(rows, "reading").items())
        },
        "shadow": _shadow_summary(rows, payout),
    }
    if simulate:
        payload["placement"] = simulate_placements(
            rows,
            payout=payout,
            cooldown_seconds=cooldown_seconds,
            reentry_chain=chain_name,
        )
        payload["trades"] = [
            {
                "timestamp": row["timestamp"],
                "day": row["day"],
                "hour_bucket": row["hour_bucket"],
                "event_id": row["event_id"],
                "trigger_level": row["trigger_level"],
                "reading": row["reading"],
                "side": row["side"],
                "probability": row["probability"],
                "raw_score": row["raw_score"],
                "win": row["win"],
                "placement": row.get("placement", "skipped"),
            }
            for row in rows
            if row["passed"]
        ]
        payload["candidate_records"] = [
            {
                "timestamp": row["timestamp"],
                "day": row["day"],
                "hour_bucket": row["hour_bucket"],
                "event_id": row["event_id"],
                "trigger_level": row["trigger_level"],
                "reading": row["reading"],
                "side": row["side"],
                "p_dir": row["p_dir"],
                "raw_score": row["raw_score"],
                "probability": row["probability"],
                "win": row["win"],
                "passed": row["passed"],
                "placement": row.get("placement", "filtered"),
            }
            for row in rows
        ]
    return payload


def _evaluate_v5_package(
    artifact_path: Path,
    dataset_paths: Sequence[Path],
    *,
    metadata: Mapping[str, object],
    assets: Optional[Sequence[str]] = None,
    payout_rate: Optional[float] = None,
    cooldown_seconds: float = 60.0,
    simulate: bool = False,
    reentry_chain: Optional[str] = None,
) -> Dict[str, object]:
    from .v5_dataset import read_v5_training_records
    from .v5_package import TrainedPackageEngineV5

    chain_name = canonical_chain_name(reentry_chain)
    allowed = list(assets) if assets else list(metadata.get("assets") or [])
    asset_name = str(allowed[0] if allowed else metadata.get("asset") or "")
    engine = TrainedPackageEngineV5(artifact_path, asset_name)
    payout = (
        float(payout_rate)
        if payout_rate is not None
        else float((metadata.get("filter") or {}).get("payout_rate", 0.86))
    )
    records = []
    allowed_set = set(allowed)
    for path in dataset_paths:
        records.extend(
            row
            for row in read_v5_training_records(Path(path))
            if not allowed_set or str(row["asset"]) in allowed_set
        )
    records.sort(key=lambda row: float(row["timestamp"]))
    if not records:
        raise ValueError("No v5 dataset rows to evaluate")
    threshold = float(engine.filter_threshold)
    rows: List[Dict[str, object]] = []
    for record in records:
        outcome = str(record.get("outcome") or "")
        if outcome not in ("win", "loss"):
            continue
        features = record["v5_features"]
        side = int(record["direction_code"])
        prediction = engine.predict_direction(
            features,
            str(record["asset"]),
            event_id=int(record["event_id"]),
            event_direction=int(record["event_direction"]),
            trigger_level=str(record["trigger_level"]),
            reading=str(record["reading"]),
            side=side,
        )
        raw = engine.predict_filter(
            features,
            asset=str(record["asset"]),
            side=side,
            up_score=prediction.up_score,
            margin=prediction.margin,
            readiness="core",
        )
        probability = float(engine.calibrate_filter(raw))
        rows.append(
            {
                "timestamp": float(record["timestamp"]),
                "asset": str(record["asset"]),
                "day": day_label(float(record["timestamp"])),
                "hour_bucket": hour_bucket(float(record["timestamp"])),
                "event_id": int(record["event_id"]),
                "trigger_level": str(record["trigger_level"]),
                "reading": str(record["reading"]),
                "side": side,
                "win": outcome == "win",
                "p_dir": float(prediction.up_score),
                "raw_score": float(raw),
                "probability": probability,
                "threshold": threshold,
                "passed": probability >= threshold,
            }
        )
    if not rows:
        raise ValueError("No non-draw v5 rows to evaluate")
    overall = _segment(rows, payout)
    payload: Dict[str, object] = {
        "artifact": str(artifact_path),
        "version": metadata.get("version"),
        "artifact_schema_version": metadata.get("artifact_schema_version"),
        "model_generation": "v5",
        "candidate_policy": engine.candidate_policy,
        "reentry_chain": chain_name,
        "assets": allowed,
        "tie_rule": "draw_excluded",
        "payout_rate": payout,
        "dead_band": 0.0,
        "filter_threshold": threshold,
        "candidates": len(rows),
        "sessions": sorted({str(r["asset"]) for r in rows}),
        "overall": overall,
        "by_asset": {
            key: _segment(group, payout)
            for key, group in sorted(_group(rows, "asset").items())
        },
        "by_day": {
            key: _segment(group, payout)
            for key, group in sorted(_group(rows, "day").items())
        },
        "by_hour_bucket": {
            key: _segment(group, payout)
            for key, group in sorted(_group(rows, "hour_bucket").items())
        },
        "by_event_id": {
            key: _segment(group, payout)
            for key, group in sorted(_group(rows, "event_id").items())
        },
        "by_trigger_level": {
            key: _segment(group, payout)
            for key, group in sorted(_group(rows, "trigger_level").items())
        },
        "by_reading": {
            key: _segment(group, payout)
            for key, group in sorted(_group(rows, "reading").items())
        },
        "shadow": _shadow_summary(rows, payout),
    }
    if simulate:
        payload["placement"] = simulate_placements(
            rows,
            payout=payout,
            cooldown_seconds=cooldown_seconds,
            reentry_chain=chain_name,
        )
        payload["trades"] = [
            {
                "timestamp": row["timestamp"],
                "day": row["day"],
                "hour_bucket": row["hour_bucket"],
                "event_id": row["event_id"],
                "trigger_level": row["trigger_level"],
                "reading": row["reading"],
                "side": row["side"],
                "probability": row["probability"],
                "raw_score": row["raw_score"],
                "win": row["win"],
                "placement": row.get("placement", "skipped"),
            }
            for row in rows
            if row["passed"]
        ]
        payload["candidate_records"] = [
            {
                "timestamp": row["timestamp"],
                "day": row["day"],
                "hour_bucket": row["hour_bucket"],
                "event_id": row["event_id"],
                "trigger_level": row["trigger_level"],
                "reading": row["reading"],
                "side": row["side"],
                "p_dir": row["p_dir"],
                "raw_score": row["raw_score"],
                "probability": row["probability"],
                "win": row["win"],
                "passed": row["passed"],
                "placement": row.get("placement", "filtered"),
            }
            for row in rows
        ]
    return payload


def _shadow_summary(
    rows: Sequence[Mapping[str, object]], payout: float
) -> Dict[str, object]:
    """Outcome summary for every evaluated candidate and admission group."""

    def _summary(items: Sequence[Mapping[str, object]]) -> Dict[str, object]:
        n = len(items)
        if not n:
            return {"n": 0, "win_rate": None, "expected_value": None}
        wins = sum(1 for item in items if item["win"])
        rate = wins / n
        return {
            "n": n,
            "wins": wins,
            "win_rate": rate,
            "expected_value": round(rate * payout - (1.0 - rate), 6),
            "pnl_stake1": round(sum(payout if item["win"] else -1.0 for item in items), 2),
        }

    passed = [r for r in rows if r["passed"]]
    rejected = [r for r in rows if not r["passed"]]
    return {
        "all_candidates": _summary(rows),
        "passed": _summary(passed),
        "rejected_by_filter": _summary(rejected),
        "by_event_id": {
            str(event_id): _summary(group)
            for event_id, group in sorted(_group(rows, "event_id").items())
        },
    }


def simulate_placements(
    rows: Sequence[Mapping[str, object]],
    *,
    payout: float,
    expiry_seconds: float = float(EVENT_EXPIRY_SECONDS),
    cooldown_seconds: float = 60.0,
    reentry_chain: Optional[str] = None,
) -> Dict[str, object]:
    """Apply one-open-per-asset, cooldown and an optional re-entry chain."""

    chain_name = canonical_chain_name(reentry_chain)
    policy = ReentryPolicy(chain_name)
    ordered = sorted(
        (row for row in rows if row["passed"]),
        key=lambda item: float(item["timestamp"]),
    )
    last_open: Optional[float] = None
    recent: Dict[tuple, float] = {}
    placed: List[Mapping[str, object]] = []
    skipped_open: List[Mapping[str, object]] = []
    skipped_cooldown: List[Mapping[str, object]] = []
    skipped_reentry: List[Mapping[str, object]] = []
    shadow_trades: List[Mapping[str, object]] = []
    by_day: Dict[str, Dict[str, float]] = {}
    for row in ordered:
        timestamp = float(row["timestamp"])
        key = (int(row["event_id"]), str(row["trigger_level"]))
        if cooldown_seconds > 0 and key in recent and timestamp - recent[key] < cooldown_seconds:
            skipped_cooldown.append(row)
            row["placement"] = "skipped_cooldown"
            continue
        if last_open is not None and timestamp - last_open < expiry_seconds:
            skipped_open.append(row)
            row["placement"] = "skipped_open"
            continue
        if policy.shadow_active:
            last_open = timestamp
            recent[key] = timestamp
            row["placement"] = "shadow"
            shadow_trades.append(row)
            policy.record_shadow(bool(row["win"]))
            continue
        if policy.enabled:
            failure = policy.check_candidate(
                side=int(row["side"]),
                event_id=int(row["event_id"]),
                trigger_level=str(row["trigger_level"]),
                probability=float(row["probability"]),
                raw_score=float(row["raw_score"]),
            )
            if failure is not None:
                row["placement"] = "skipped_reentry"
                skipped_reentry.append(row)
                continue
        last_open = timestamp
        recent[key] = timestamp
        row["placement"] = "placed"
        placed.append(row)
        if policy.enabled:
            policy.record_placed(
                "win" if row["win"] else "loss",
                side=int(row["side"]),
                event_id=int(row["event_id"]),
                trigger_level=str(row["trigger_level"]),
            )
        day = str(row["day"])
        bucket = by_day.setdefault(
            day, {"placed": 0, "wins": 0, "losses": 0, "pnl": 0.0}
        )
        bucket["placed"] += 1
        if row["win"]:
            bucket["wins"] += 1
            bucket["pnl"] += payout
        else:
            bucket["losses"] += 1
            bucket["pnl"] -= 1.0

    def _rate(items: Sequence[Mapping[str, object]]):
        if not items:
            return None, None, None
        wins = sum(1 for item in items if item["win"])
        rate = wins / len(items)
        low, high = _wilson(wins, len(items))
        ev = rate * payout - (1.0 - rate)
        return rate, ev, (low, high)

    def _placed_group(items: Sequence[Mapping[str, object]]) -> Dict[str, object]:
        wins = sum(1 for item in items if item["win"])
        count = len(items)
        return {
            "placed": count,
            "wins": wins,
            "losses": count - wins,
            "win_rate": (wins / count) if count else None,
            "pnl_stake1": round(
                sum(payout if item["win"] else -1.0 for item in items), 2
            ),
        }

    placed_rate, placed_ev, placed_ci = _rate(placed)
    skipped_rate, _, _ = _rate(skipped_open + skipped_cooldown)
    skipped_reentry_rate, _, _ = _rate(skipped_reentry)
    shadow_rate, _, _ = _rate(shadow_trades)
    if rows:
        first = min(float(r["timestamp"]) for r in rows)
        last = max(float(r["timestamp"]) for r in rows)
        span_hours = max((last - first) / 3600.0, 1e-9)
    else:
        span_hours = 0.0
    distinct_timestamps = len({round(float(r["timestamp"]), 6) for r in ordered})
    return {
        "passed": len(ordered),
        "distinct_timestamps": distinct_timestamps,
        "reentry_chain": chain_name,
        "placed": len(placed),
        "skipped_open": len(skipped_open),
        "skipped_cooldown": len(skipped_cooldown),
        "skipped_reentry": len(skipped_reentry),
        "skipped_reentry_win_rate": skipped_reentry_rate,
        "shadow_trades": len(shadow_trades),
        "shadow_win_rate": shadow_rate,
        "placed_per_hour": round(len(placed) / span_hours, 2) if span_hours else 0.0,
        "span_hours": round(span_hours, 2),
        "placed_win_rate": placed_rate,
        "placed_expected_value": None if placed_ev is None else round(placed_ev, 6),
        "placed_ci95": list(placed_ci) if placed_ci and placed_ci[0] is not None else None,
        "skipped_win_rate": skipped_rate,
        "placed_pnl_stake1": round(
            sum(payout if r["win"] else -1.0 for r in placed), 2
        ),
        "by_day": {
            day: {
                "placed": int(value["placed"]),
                "wins": int(value["wins"]),
                "losses": int(value["losses"]),
                "win_rate": (
                    value["wins"] / value["placed"] if value["placed"] else None
                ),
                "pnl_stake1": round(value["pnl"], 2),
            }
            for day, value in sorted(by_day.items())
        },
        "by_hour_bucket": {
            key: _placed_group(group)
            for key, group in sorted(
                _group(placed, "hour_bucket").items()
            )
        }
        if placed
        else {},
        "by_event_id": {
            key: _placed_group(group)
            for key, group in sorted(_group(placed, "event_id").items())
        }
        if placed
        else {},
        "by_reading": {
            key: _placed_group(group)
            for key, group in sorted(_group(placed, "reading").items())
        }
        if placed
        else {},
        "cooldown_seconds": cooldown_seconds,
    }


__all__ = [
    "evaluate_package",
    "hour_bucket",
    "day_label",
    "simulate_placements",
]
