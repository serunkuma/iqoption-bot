"""Session-level evaluation for trained event packages.

The package trainer evaluates time-ordered outer folds. This module replays a
frozen package over a dataset and reports the same candidate-level metrics per
UTC trading day, per hour bucket and per asset, so leave-one-session-out work
can answer "which model wins which session" instead of only "which model wins
the last 20% of the week".
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from .contract import EVENT_EXPIRY_SECONDS
from .dataset import read_training_records
from .regimes import ACTIVITY_FEATURE, profile_for

HOUR_BUCKETS: Tuple[Tuple[str, int, int], ...] = (
    ("asia", 0, 7),
    ("london", 7, 12),
    ("overlap", 12, 16),
    ("us", 16, 21),
    ("late", 21, 24),
)

_EXPIRY_KEY = str(EVENT_EXPIRY_SECONDS)


def hour_bucket(timestamp: float) -> str:
    """Return the UTC session bucket for an epoch-seconds timestamp."""

    hour = datetime.fromtimestamp(float(timestamp), tz=timezone.utc).hour
    for name, start, end in HOUR_BUCKETS:
        if start <= hour < end:
            return name
    return "late"


def day_label(timestamp: float) -> str:
    return datetime.fromtimestamp(float(timestamp), tz=timezone.utc).strftime(
        "%Y-%m-%d"
    )


def split_dataset_by_session(
    dataset_path: Path, output_dir: Path
) -> List[Dict[str, object]]:
    """Write one JSONL file per dataset session id.

    The session id is the tick-capture file stem recorded at build time, so a
    five-day week splits into five session files that the trainer can combine
    for leave-one-session-out folds.
    """

    dataset_path = Path(dataset_path)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    handles: Dict[str, object] = {}
    counts: Dict[str, int] = {}
    try:
        with dataset_path.open("r", encoding="utf-8") as source:
            for line in source:
                if not line.strip():
                    continue
                row = json.loads(line)
                session_id = str(
                    (row.get("provenance") or {}).get("session_id", "unknown")
                )
                handle = handles.get(session_id)
                if handle is None:
                    safe = "".join(
                        character if character.isalnum() or character in "-_." else "_"
                        for character in session_id
                    )
                    handle = (output_dir / f"{safe}.jsonl").open(
                        "w", encoding="utf-8"
                    )
                    handles[session_id] = handle
                    counts[session_id] = 0
                handle.write(json.dumps(row, default=str) + "\n")
                counts[session_id] += 1
    finally:
        for handle in handles.values():
            handle.close()

    results: List[Dict[str, object]] = []
    for session_id, count in sorted(counts.items()):
        safe = "".join(
            character if character.isalnum() or character in "-_." else "_"
            for character in session_id
        )
        results.append(
            {
                "session_id": session_id,
                "rows": count,
                "path": str(output_dir / f"{safe}.jsonl"),
            }
        )
    return results


def evaluate_package(
    artifact_path: Path,
    dataset_paths: Sequence[Path],
    *,
    assets: Optional[Sequence[str]] = None,
    tie_rule: Optional[str] = None,
    payout_rate: Optional[float] = None,
) -> Dict[str, object]:
    """Score a frozen package on datasets and report segment metrics."""

    from . import package_training as training

    try:
        import joblib
        import numpy as np
        from sklearn.metrics import roc_auc_score
    except ImportError as exc:  # pragma: no cover - environment guard
        raise RuntimeError(
            "Session evaluation requires scikit-learn, numpy and joblib"
        ) from exc

    artifact_path = Path(artifact_path)
    metadata = json.loads(
        (artifact_path / "metadata.json").read_text(encoding="utf-8")
    )
    asset_columns = list(
        metadata.get("asset_columns") or metadata.get("assets") or []
    )
    allowed = list(assets) if assets else list(metadata.get("assets") or [])
    tie_rule = tie_rule or str(
        (metadata.get("label_rule") or {}).get("tie_rule", "push")
    )
    payout = (
        float(payout_rate)
        if payout_rate is not None
        else float((metadata.get("filter") or {}).get("payout_rate", 0.92))
    )

    directional = joblib.load(
        artifact_path / f"directional_{EVENT_EXPIRY_SECONDS}s.joblib"
    )
    filter_model = joblib.load(artifact_path / "filter.joblib")
    filter_meta = metadata["filter"]
    preprocessor = filter_meta["preprocessor"]
    dead_band = float(metadata["directional"]["dead_band"])
    threshold = float(filter_meta["threshold"])
    location_policy = filter_meta.get("location_policy") or {}
    penalty = float(location_policy.get("continuation_penalty", 0.0))
    boost = float(location_policy.get("rotation_boost", 0.0))

    records = training._load_records(list(dataset_paths), allowed)
    usable = [row for row in records if _EXPIRY_KEY in row["delta_pips_by_expiry"]]
    usable.sort(key=lambda row: float(row["timestamp"]))
    if not usable:
        raise ValueError("No 60-second rows to evaluate")

    medians = metadata["directional"]["preprocessor"]["medians"]
    matrix = training._direction_matrix_with_medians(
        usable, list(range(len(usable))), medians, asset_columns, np
    )
    up_scores = directional.predict_proba(matrix)[:, 1]
    deltas = np.asarray(
        [float(row["delta_pips_by_expiry"][_EXPIRY_KEY]) for row in usable],
        dtype=float,
    )

    keys: List[Tuple[str, str, str, str]] = []
    meta_rows = []
    for index, row in enumerate(usable):
        row_meta = training._meta_for_test(
            [index],
            [float(up_scores[index])],
            usable,
            deltas,
            tie_rule,
        )
        timestamp = float(row["timestamp"])
        session_id = str((row.get("provenance") or {}).get("session_id", "unknown"))
        for meta_row in row_meta:
            meta_rows.append(meta_row)
            keys.append(
                (
                    str(row["asset"]),
                    session_id,
                    day_label(timestamp),
                    hour_bucket(timestamp),
                )
            )

    raw_scores = training._score_meta_rows(
        filter_model, preprocessor, meta_rows, np
    )
    regime_document = metadata.get("regime_profiles") or {}
    effective: List[Dict[str, object]] = []
    for meta_row, raw_score in zip(meta_rows, raw_scores):
        regime_key_value, profile = profile_for(
            regime_document,
            meta_row.timestamp,
            {ACTIVITY_FEATURE: meta_row.activity_value},
        )
        if profile is None:
            regime = "global"
            enabled = True
            row_dead_band = dead_band
            row_threshold = threshold
            policy = location_policy
        else:
            regime = regime_key_value or "unknown"
            enabled = bool(profile.get("enabled", True))
            row_dead_band = float(profile.get("dead_band", dead_band))
            row_threshold = float(profile.get("filter_threshold", threshold))
            policy = profile.get("location_policy") or location_policy or {}
        penalty_row = float(policy.get("continuation_penalty", 0.0))
        boost_row = float(policy.get("rotation_boost", 0.0))
        score = float(raw_score) + training._location_adjustment(
            meta_row, penalty_row, boost_row
        )
        effective.append(
            {
                "row": meta_row,
                "score": score,
                "regime": regime,
                "enabled": enabled,
                "dead_band": row_dead_band,
                "threshold": row_threshold,
            }
        )

    def segment(indices: Sequence[int]) -> Dict[str, object]:
        entries = [effective[index] for index in indices]
        enabled_entries = [entry for entry in entries if entry["enabled"]]
        candidates = [
            entry
            for entry in enabled_entries
            if entry["row"].margin >= entry["dead_band"]
        ]
        passed = [
            entry for entry in candidates if entry["score"] >= entry["threshold"]
        ]
        directional_correct = sum(
            1 for entry in candidates if entry["row"].direction_correct
        )
        directional_accuracy = (
            directional_correct / len(candidates) if candidates else None
        )
        coverage = len(passed) / max(len(candidates), 1) if candidates else 0.0
        win_rate = (
            mean([1.0 if entry["row"].win else 0.0 for entry in passed])
            if passed
            else None
        )
        base_win_rate = (
            mean([1.0 if entry["row"].win else 0.0 for entry in candidates])
            if candidates
            else None
        )
        metrics: Dict[str, object] = {
            "test_rows": len(entries),
            "directional_candidates": len(candidates),
            "directional_accuracy": directional_accuracy,
            "filter_passed": len(passed),
            "filter_coverage": coverage,
            "filter_win_rate": win_rate,
            "base_win_rate": base_win_rate,
            "filter_win_lift": (
                None
                if win_rate is None or base_win_rate is None
                else win_rate - base_win_rate
            ),
            "blocked_winners": sum(
                1
                for entry in enabled_entries
                if entry["score"] < entry["threshold"] and entry["row"].win
            ),
            "blocked_losers": sum(
                1
                for entry in enabled_entries
                if entry["score"] < entry["threshold"] and not entry["row"].win
            ),
            "regime_disabled": len(entries) - len(enabled_entries),
        }
        metrics["expected_value"] = (
            None
            if win_rate is None
            else round(float(win_rate) * payout - (1.0 - float(win_rate)), 6)
        )
        metrics["payout_rate"] = payout
        if enabled_entries:
            labels = [1 if entry["row"].win else 0 for entry in enabled_entries]
            scores_all = [float(entry["score"]) for entry in enabled_entries]
            if len(set(labels)) > 1:
                metrics["filter_auc"] = float(roc_auc_score(labels, scores_all))
            else:
                metrics["filter_auc"] = None
        else:
            metrics["filter_auc"] = None
        return metrics

    def grouped(position: int) -> Dict[str, Dict[str, object]]:
        buckets: Dict[str, List[int]] = {}
        for index, key in enumerate(keys):
            buckets.setdefault(key[position], []).append(index)
        return {
            name: segment(indices) for name, indices in sorted(buckets.items())
        }

    def grouped_regime() -> Dict[str, Dict[str, object]]:
        buckets: Dict[str, List[int]] = {}
        for index, entry in enumerate(effective):
            buckets.setdefault(str(entry["regime"]), []).append(index)
        return {
            name: segment(indices) for name, indices in sorted(buckets.items())
        }

    overall = segment(list(range(len(meta_rows))))
    return {
        "artifact": str(artifact_path),
        "version": metadata.get("version"),
        "assets": allowed,
        "tie_rule": tie_rule,
        "payout_rate": payout,
        "dead_band": dead_band,
        "filter_threshold": threshold,
        "regime_profiles": regime_document,
        "sessions": sorted({key[1] for key in keys}),
        "candidates": len(meta_rows),
        "overall": overall,
        "by_asset": grouped(0),
        "by_session": grouped(1),
        "by_day": grouped(2),
        "by_hour_bucket": grouped(3),
        "by_regime": grouped_regime(),
    }


def evaluate_package_one_per_minute(
    artifact_path: Path,
    dataset_paths: Sequence[Path],
    *,
    assets: Optional[Sequence[str]] = None,
    tie_rule: Optional[str] = None,
    payout_rate: Optional[float] = None,
) -> Dict[str, object]:
    """Score a frozen package with at most one selected candidate per minute."""

    from . import package_training as training

    try:
        import joblib
        import numpy as np
    except ImportError as exc:  # pragma: no cover - environment guard
        raise RuntimeError(
            "One-per-minute evaluation requires scikit-learn, numpy and joblib"
        ) from exc

    artifact_path = Path(artifact_path)
    metadata = json.loads(
        (artifact_path / "metadata.json").read_text(encoding="utf-8")
    )
    asset_columns = list(
        metadata.get("asset_columns") or metadata.get("assets") or []
    )
    allowed = list(assets) if assets else list(metadata.get("assets") or [])
    tie_rule = tie_rule or str(
        (metadata.get("label_rule") or {}).get("tie_rule", "push")
    )
    payout = (
        float(payout_rate)
        if payout_rate is not None
        else float((metadata.get("filter") or {}).get("payout_rate", 0.92))
    )
    directional = joblib.load(
        artifact_path / f"directional_{EVENT_EXPIRY_SECONDS}s.joblib"
    )
    filter_model = joblib.load(artifact_path / "filter.joblib")
    filter_meta = metadata["filter"]
    preprocessor = filter_meta["preprocessor"]
    dead_band = float(metadata["directional"]["dead_band"])
    threshold = float(filter_meta["threshold"])
    location_policy = filter_meta.get("location_policy") or {}
    regime_document = metadata.get("regime_profiles") or {}

    records = training._load_records(list(dataset_paths), allowed)
    usable = [row for row in records if _EXPIRY_KEY in row["delta_pips_by_expiry"]]
    usable.sort(key=lambda row: float(row["timestamp"]))
    if not usable:
        raise ValueError("No 60-second rows to evaluate")

    medians = metadata["directional"]["preprocessor"]["medians"]
    matrix = training._direction_matrix_with_medians(
        usable, list(range(len(usable))), medians, asset_columns, np
    )
    up_scores = directional.predict_proba(matrix)[:, 1]
    deltas = np.asarray(
        [float(row["delta_pips_by_expiry"][_EXPIRY_KEY]) for row in usable],
        dtype=float,
    )

    entries: List[Dict[str, object]] = []
    for index, row in enumerate(usable):
        row_meta = training._meta_for_test(
            [index],
            [float(up_scores[index])],
            usable,
            deltas,
            tie_rule,
        )
        timestamp = float(row["timestamp"])
        session_id = str((row.get("provenance") or {}).get("session_id", "unknown"))
        for meta_row in row_meta:
            key, profile = profile_for(
                regime_document,
                meta_row.timestamp,
                {ACTIVITY_FEATURE: meta_row.activity_value},
            )
            if profile is None:
                regime = "global"
                enabled = True
                row_dead_band = dead_band
                row_threshold = threshold
                policy = location_policy
            else:
                regime = key or "unknown"
                enabled = bool(profile.get("enabled", True))
                row_dead_band = float(profile.get("dead_band", dead_band))
                row_threshold = float(profile.get("filter_threshold", threshold))
                policy = profile.get("location_policy") or location_policy or {}
            raw_score = 0.0
            entries.append(
                {
                    "row": meta_row,
                    "timestamp": timestamp,
                    "session": session_id,
                    "day": day_label(timestamp),
                    "hour_bucket": hour_bucket(timestamp),
                    "regime": regime,
                    "enabled": enabled,
                    "dead_band": row_dead_band,
                    "threshold": row_threshold,
                    "policy": policy,
                    "score": 0.0,
                }
            )

    raw_scores = training._score_meta_rows(
        filter_model, preprocessor, [entry["row"] for entry in entries], np
    )
    for entry, raw_score in zip(entries, raw_scores):
        policy = entry["policy"]
        entry["score"] = float(raw_score) + training._location_adjustment(
            entry["row"],
            float(policy.get("continuation_penalty", 0.0)),
            float(policy.get("rotation_boost", 0.0)),
        )

    minutes: Dict[int, List[Dict[str, object]]] = {}
    minute_has_candidate = set()
    all_candidates = []
    for entry in entries:
        if not entry["enabled"]:
            continue
        minute = int(float(entry["timestamp"]) // 60)
        minute_has_candidate.add(minute)
        if float(entry["row"].margin) < float(entry["dead_band"]):
            continue
        all_candidates.append(entry)
        minutes.setdefault(minute, []).append(entry)

    selected = []
    for minute, candidates in minutes.items():
        passed = [
            entry for entry in candidates if float(entry["score"]) >= float(entry["threshold"])
        ]
        if not passed:
            continue
        selected.append(
            max(
                passed,
                key=lambda entry: (float(entry["score"]), float(entry["row"].margin)),
            )
        )

    def metrics(rows: Sequence[Mapping[str, object]]) -> Dict[str, object]:
        n = len(rows)
        wins = sum(1 for row in rows if row["row"].win)
        rate = wins / n if n else None
        low, high = _wilson(wins, n)
        return {
            "n": n,
            "wins": wins,
            "win_rate": rate,
            "wilson95_low": low if n else None,
            "wilson95_high": high if n else None,
            "expected_value": (rate * payout - (1 - rate)) if rate is not None else None,
        }

    def grouped(key: str, rows: Sequence[Mapping[str, object]]) -> Dict[str, Dict[str, object]]:
        buckets: Dict[str, List[Mapping[str, object]]] = {}
        for row in rows:
            buckets.setdefault(str(row[key]), []).append(row)
        return {name: metrics(items) for name, items in sorted(buckets.items())}

    timestamps = [float(entry["timestamp"]) for entry in entries]
    span_hours = (max(timestamps) - min(timestamps)) / 3600.0 if timestamps else 0.0
    coverage = (
        len(selected) / len(minute_has_candidate) if minute_has_candidate else 0.0
    )
    payload = {
        "artifact": str(artifact_path),
        "version": metadata.get("version"),
        "assets": allowed,
        "tie_rule": tie_rule,
        "payout_rate": payout,
        "minutes_with_candidate": len(minute_has_candidate),
        "all_candidates": metrics(all_candidates),
        "selected": metrics(selected),
        "coverage": coverage,
        "span_hours": span_hours,
        "trades_per_hour": (len(selected) / span_hours) if span_hours else None,
        "by_session": grouped("session", selected),
        "by_day": grouped("day", selected),
        "by_hour_bucket": grouped("hour_bucket", selected),
        "by_regime": grouped("regime", selected),
    }
    return payload


def _wilson(wins: int, n: int, z: float = 1.96) -> Tuple[float, float]:
    if n <= 0:
        return 0.0, 1.0
    p = wins / n
    denominator = 1.0 + z * z / n
    centre = (p + z * z / (2 * n)) / denominator
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denominator
    return max(0.0, centre - half), min(1.0, centre + half)


def render_markdown(payload: Mapping[str, object]) -> str:
    def rate(value: object) -> str:
        if value is None:
            return "n/a"
        return f"{float(value):.3f}"

    def pct(value: object) -> str:
        if value is None:
            return "n/a"
        return f"{100.0 * float(value):.1f}%"

    lines = [
        "# Session Evaluation",
        "",
        f"- Package: `{payload['artifact']}`",
        f"- Version: `{payload['version']}`",
        f"- Assets: {', '.join(payload['assets'])}",
        f"- Tie rule: {payload['tie_rule']}",
        f"- Payout: {payload['payout_rate']}",
        f"- Dead band: {payload['dead_band']}",
        f"- Filter threshold: {payload['filter_threshold']}",
        f"- Candidates: {payload['candidates']}",
        "",
        "## Overall",
        "",
        _overall_line(payload["overall"], rate, pct),
        "",
    ]
    for title, key in (
        ("By Session", "by_session"),
        ("By Day", "by_day"),
        ("By Hour Bucket", "by_hour_bucket"),
        ("By Asset", "by_asset"),
        ("By Regime", "by_regime"),
    ):
        lines += [
            f"## {title}",
            "",
            "| Segment | Candidates | Passed | Coverage | Win rate | Base | Lift | EV | Disabled |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for name, stats in payload.get(key, {}).items():
            lines.append(
                f"| {name} | {stats['directional_candidates']} | "
                f"{stats['filter_passed']} | {pct(stats['filter_coverage'])} | "
                f"{rate(stats['filter_win_rate'])} | {rate(stats['base_win_rate'])} | "
                f"{rate(stats['filter_win_lift'])} | {rate(stats['expected_value'])} | "
                f"{int(stats.get('regime_disabled', 0))} |"
            )
        lines.append("")
    profiles = (payload.get("regime_profiles") or {}).get("profiles") or {}
    if profiles:
        lines += [
            "## Regime Profiles",
            "",
            "| Regime | Enabled | Dead band | Threshold | Samples | Coverage | Win rate | EV |",
            "|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for name, profile in sorted(profiles.items()):
            lines.append(
                f"| {name} | {bool(profile.get('enabled'))} | "
                f"{rate(profile.get('dead_band'))} | "
                f"{rate(profile.get('filter_threshold'))} | "
                f"{int(profile.get('samples', 0))} | "
                f"{pct(profile.get('coverage'))} | "
                f"{rate(profile.get('win_rate'))} | "
                f"{rate(profile.get('expected_value'))} |"
            )
        lines.append("")
    return "\n".join(lines)


def _overall_line(stats: Mapping[str, object], rate, pct) -> str:
    return (
        f"- Candidates: {stats['directional_candidates']}, "
        f"passed: {stats['filter_passed']} "
        f"({pct(stats['filter_coverage'])}), "
        f"win rate {rate(stats['filter_win_rate'])} vs base "
        f"{rate(stats['base_win_rate'])}, lift {rate(stats['filter_win_lift'])}, "
        f"EV {rate(stats['expected_value'])}"
    )


__all__ = [
    "HOUR_BUCKETS",
    "day_label",
    "evaluate_package",
    "hour_bucket",
    "render_markdown",
    "split_dataset_by_session",
]
