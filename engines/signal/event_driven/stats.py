"""Statistics over candidate ledgers.

Descriptive measurement, not calibration: feature coverage and correlation with
the signed forward move, block-bootstrap intervals by minute, split-half
stability, and the reliability of the score. The headline sample is one
observation per asset-minute so overlapping windows do not inflate confidence.
"""

from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .feature_schema import FEATURE_NAMES
from .labels import EXPIRY_SECONDS
from .ledger import wilson_interval

SCORE_BUCKETS: Tuple[float, ...] = (0.55, 0.60, 0.65, 0.70, 0.75, 0.80, 0.85)


def load_ledger_rows(
    directories: Sequence[Path],
    horizon: int,
) -> List[Dict[str, Any]]:
    """Join candidates and labels for one horizon across one or more ledgers."""
    if horizon not in EXPIRY_SECONDS:
        raise ValueError(f"Unsupported horizon: {horizon}")
    rows: List[Dict[str, Any]] = []
    for directory in directories:
        directory = Path(directory)
        candidates_path = directory / "candidates.jsonl"
        labels_path = directory / "labels.jsonl"
        if not candidates_path.exists():
            raise FileNotFoundError(f"Missing {candidates_path}")
        labels: Dict[str, Dict[str, Any]] = {}
        if labels_path.exists():
            with labels_path.open("r", encoding="utf-8") as source:
                for line in source:
                    if not line.strip():
                        continue
                    label = json.loads(line)
                    if int(label.get("expiry", -1)) != horizon or label.get("missing"):
                        continue
                    labels[str(label["candidate_id"])] = label
        with candidates_path.open("r", encoding="utf-8") as source:
            for line in source:
                if not line.strip():
                    continue
                candidate = json.loads(line)
                label = labels.get(str(candidate["candidate_id"]))
                if label is None:
                    continue
                rows.append(
                    {
                        "asset": candidate.get("asset"),
                        "timestamp": float(candidate["timestamp"]),
                        "features": candidate.get("features") or [],
                        "score": candidate.get("score"),
                        "probability": candidate.get("probability"),
                        "admitted": bool(candidate.get("admitted")),
                        "reason": candidate.get("reason"),
                        "event_id": candidate.get("event_id"),
                        "event_direction": candidate.get("event_direction"),
                        "reading": candidate.get("reading"),
                        "level": candidate.get("level"),
                        "direction_code": candidate.get("direction_code"),
                        "delta_pips": float(label.get("delta_pips", 0.0)),
                        "win": label.get("win"),
                    }
                )
    return rows


def dedupe_per_asset_minute(rows: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Keep the first observation per asset-minute to remove overlap."""
    seen = set()
    out: List[Dict[str, Any]] = []
    for row in rows:
        key = (row["asset"], int(float(row["timestamp"]) // 60))
        if key in seen:
            continue
        seen.add(key)
        out.append(dict(row))
    return out


def _rankdata(values: Sequence[float]):
    import numpy as np

    x = np.asarray(values, dtype=float)
    order = np.argsort(x, kind="mergesort")
    ranks = np.empty(len(x), dtype=float)
    ranks[order] = np.arange(1, len(x) + 1, dtype=float)
    sorted_values = x[order]
    index = 0
    while index < len(sorted_values):
        end = index
        while (
            end + 1 < len(sorted_values)
            and sorted_values[end + 1] == sorted_values[index]
        ):
            end += 1
        if end > index:
            average = (index + end + 2) / 2.0
            ranks[order[index : end + 1]] = average
        index = end + 1
    return ranks


def spearman(x: Sequence[float], y: Sequence[float]) -> float:
    if len(x) < 3 or len(x) != len(y):
        return 0.0
    import numpy as np

    rx = _rankdata(x)
    ry = _rankdata(y)
    rx = rx - rx.mean()
    ry = ry - ry.mean()
    denominator = float(np.sqrt((rx * rx).sum() * (ry * ry).sum()))
    return float((rx * ry).sum() / denominator) if denominator else 0.0


def auc_up(x: Sequence[float], positive: Sequence[bool]) -> float:
    """Probability that a positive case has a larger feature value."""
    n = len(x)
    positives = int(sum(1 for value in positive if value))
    negatives = n - positives
    if positives == 0 or negatives == 0:
        return float("nan")
    ranks = _rankdata(x)
    rank_sum = sum(
        float(rank) for rank, flag in zip(ranks, positive) if flag
    )
    return (rank_sum - positives * (positives + 1) / 2.0) / (positives * negatives)


def _minutes(rows: Sequence[Mapping[str, Any]]) -> List[int]:
    return [int(float(row["timestamp"]) // 60) for row in rows]


def bootstrap_interval(
    x: Sequence[float],
    y: Sequence[float],
    minutes: Sequence[int],
    resamples: int = 200,
    seed: int = 7,
) -> Tuple[float, float]:
    """90% block-bootstrap interval, resampling whole minutes."""
    if resamples <= 0 or len(x) < 20:
        return (float("nan"), float("nan"))
    import numpy as np

    rng = np.random.default_rng(seed)
    minute_array = np.asarray(minutes)
    unique = np.unique(minute_array)
    groups = {int(value): np.where(minute_array == value)[0] for value in unique}
    x_array = np.asarray(x, dtype=float)
    y_array = np.asarray(y, dtype=float)
    samples = []
    for _ in range(resamples):
        picked = rng.choice(unique, size=len(unique), replace=True)
        indices = np.concatenate([groups[int(value)] for value in picked])
        samples.append(spearman(x_array[indices], y_array[indices]))
    samples.sort()
    low = samples[int(0.05 * len(samples))]
    high = samples[min(len(samples) - 1, int(0.95 * len(samples)))]
    return (float(low), float(high))


def split_half(
    x: Sequence[float],
    y: Sequence[float],
    timestamps: Sequence[float],
) -> Tuple[float, float]:
    if len(x) < 6:
        return (0.0, 0.0)
    median = sorted(timestamps)[len(timestamps) // 2]
    first = [i for i, value in enumerate(timestamps) if value < median]
    second = [i for i, value in enumerate(timestamps) if value >= median]
    return (
        spearman([x[i] for i in first], [y[i] for i in first]),
        spearman([x[i] for i in second], [y[i] for i in second]),
    )


def feature_table(
    rows: Sequence[Mapping[str, Any]],
    *,
    resamples: int = 200,
) -> List[Dict[str, Any]]:
    """Univariate feature statistics on the de-overlapped sample."""
    if not rows:
        return []
    minutes = _minutes(rows)
    deltas = [float(row["delta_pips"]) for row in rows]
    up = [value > 0 for value in deltas]
    timestamps = [float(row["timestamp"]) for row in rows]
    table = []
    for index, name in enumerate(FEATURE_NAMES):
        pairs = [
            (float(row["features"][index]), float(row["delta_pips"]))
            for row in rows
            if index < len(row["features"]) and row["features"][index] is not None
        ]
        if len(pairs) < 10 or len({value for value, _ in pairs}) < 2:
            continue
        x = [value for value, _ in pairs]
        y = [value for _, value in pairs]
        flags = [value > 0 for value in y]
        kept_minutes = [
            minutes[i]
            for i, row in enumerate(rows)
            if index < len(row["features"]) and row["features"][index] is not None
        ]
        pair_timestamps = [
            timestamps[i]
            for i, row in enumerate(rows)
            if index < len(row["features"]) and row["features"][index] is not None
        ]
        low, high = bootstrap_interval(x, y, kept_minutes, resamples)
        first, second = split_half(x, y, pair_timestamps)
        table.append(
            {
                "feature": name,
                "coverage": len(pairs) / len(rows),
                "n": len(pairs),
                "spearman": spearman(x, y),
                "auc_up": auc_up(x, flags),
                "bootstrap_low": low,
                "bootstrap_high": high,
                "split_half_first": first,
                "split_half_second": second,
            }
        )
    table.sort(key=lambda item: -abs(item["spearman"]))
    return table


def reliability_table(rows: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Win rate by score bucket for candidates with a direction."""
    buckets: Dict[str, Dict[str, int]] = defaultdict(
        lambda: {"decided": 0, "wins": 0}
    )
    for row in rows:
        if row.get("direction_code") is None:
            continue
        win = row.get("win")
        if win is None:
            continue
        score = row.get("probability")
        if score is None:
            score = row.get("score")
        if score is None:
            continue
        label = _bucket_label(float(score))
        buckets[label]["decided"] += 1
        if win:
            buckets[label]["wins"] += 1
    table = []
    for label in sorted(buckets):
        entry = buckets[label]
        decided = entry["decided"]
        wins = entry["wins"]
        low, high = wilson_interval(wins, decided)
        table.append(
            {
                "bucket": label,
                "decided": decided,
                "wins": wins,
                "win_rate": wins / decided if decided else None,
                "low": low,
                "high": high,
            }
        )
    return table


def group_table(
    rows: Sequence[Mapping[str, Any]],
    key: str,
) -> Dict[str, Dict[str, Any]]:
    groups: Dict[str, Dict[str, int]] = defaultdict(lambda: {"decided": 0, "wins": 0})
    for row in rows:
        win = row.get("win")
        if win is None:
            continue
        value = row.get(key)
        label = "all" if value is None else str(value)
        groups[label]["decided"] += 1
        if win:
            groups[label]["wins"] += 1
    out = {}
    for label in sorted(groups):
        entry = groups[label]
        decided = entry["decided"]
        wins = entry["wins"]
        low, high = wilson_interval(wins, decided)
        out[label] = {
            "decided": decided,
            "wins": wins,
            "win_rate": wins / decided if decided else None,
            "low": low,
            "high": high,
        }
    return out


def _payout_ev(rate: float, payout: float) -> float:
    """Expected value per unit stake for a binary payout."""
    return rate * payout - (1.0 - rate)


def _shrunk_rate(wins: int, n: int, prior: float, strength: float = 20.0) -> float:
    """Empirical-Bayes shrinkage toward the pooled base rate."""
    if n <= 0:
        return prior
    return (wins + prior * strength) / (n + strength)


def _segment_key(row: Mapping[str, Any], key: str) -> Optional[str]:
    if key == "event":
        value = row.get("event_id")
    elif key == "reading":
        value = row.get("reading")
    elif key == "direction":
        code = row.get("direction_code")
        value = {1: "CALL", -1: "PUT"}.get(code) if code is not None else None
    elif key == "score_bucket":
        score = row.get("probability")
        if score is None:
            score = row.get("score")
        value = _bucket_label(float(score)) if score is not None else None
    elif key == "hour":
        import datetime

        value = datetime.datetime.fromtimestamp(
            float(row["timestamp"]), tz=datetime.timezone.utc
        ).hour
    elif key == "asset":
        value = row.get("asset")
    else:
        value = row.get(key)
    return None if value is None else str(value)


def segment_table(
    rows: Sequence[Mapping[str, Any]],
    key: str,
    *,
    payout: float = 0.86,
    min_n: int = 1,
) -> List[Dict[str, Any]]:
    """Win rate, interval and EV for one segment definition."""
    base_rows = [row for row in rows if row.get("win") is not None]
    base_wins = sum(1 for row in base_rows if row.get("win"))
    prior = (base_wins / len(base_rows)) if base_rows else 0.5
    groups: Dict[str, Dict[str, int]] = {}
    for row in base_rows:
        label = _segment_key(row, key)
        if label is None:
            continue
        entry = groups.setdefault(label, {"decided": 0, "wins": 0})
        entry["decided"] += 1
        if row.get("win"):
            entry["wins"] += 1
    table = []
    for label, entry in groups.items():
        n = entry["decided"]
        if n < min_n:
            continue
        wins = entry["wins"]
        low, high = wilson_interval(wins, n)
        shrunk = _shrunk_rate(wins, n, prior)
        table.append(
            {
                "segment": f"{key}={label}",
                "decided": n,
                "wins": wins,
                "win_rate": wins / n,
                "win_rate_low": low,
                "win_rate_high": high,
                "shrunk_win_rate": shrunk,
                "ev": _payout_ev(shrunk, payout),
                "ev_low": _payout_ev(low, payout),
                "ev_high": _payout_ev(high, payout),
            }
        )
    table.sort(key=lambda item: (-item["ev"], -item["decided"]))
    return table


def most_probable(
    rows: Sequence[Mapping[str, Any]],
    *,
    payout: float = 0.86,
    min_n: int = 30,
    top: int = 20,
) -> List[Dict[str, Any]]:
    """Rank segments by shrunk EV, keeping only those with enough evidence."""
    combined: List[Dict[str, Any]] = []
    for key in ("event", "reading", "direction", "score_bucket", "hour", "asset"):
        combined.extend(segment_table(rows, key, payout=payout, min_n=min_n))
    combined.sort(key=lambda item: (-item["ev"], -item["decided"]))
    return combined[:top]


def build_stats(
    directories: Sequence[Path],
    horizon: int,
    *,
    resamples: int = 200,
    payout: float = 0.86,
) -> Dict[str, Any]:
    rows = load_ledger_rows(directories, horizon)
    deduped = dedupe_per_asset_minute(rows)
    per_asset: Dict[str, Dict[str, Any]] = {}
    for asset in sorted({row["asset"] for row in deduped}):
        asset_rows = [row for row in deduped if row["asset"] == asset]
        table = feature_table(asset_rows, resamples=min(resamples, 100))
        per_asset[asset] = {
            "rows": len(asset_rows),
            "minutes": len({int(row["timestamp"] // 60) for row in asset_rows}),
            "features": table,
        }
    tests = max(1, len(FEATURE_NAMES))
    return {
        "directories": [str(path) for path in directories],
        "horizon_seconds": horizon,
        "candidates": len(rows),
        "independent_observations": len(deduped),
        "assets": sorted(per_asset),
        "per_asset": per_asset,
        "feature_table": feature_table(deduped, resamples=resamples),
        "reliability": reliability_table(deduped),
        "by_reason": group_table(deduped, "reason"),
        "by_event": group_table(deduped, "event_id"),
        "by_reading": group_table(deduped, "reading"),
        "by_level": group_table(deduped, "level"),
        "segments": {
            key: segment_table(deduped, key, payout=payout)
            for key in ("event", "reading", "direction", "score_bucket", "hour", "asset")
        },
        "most_probable": most_probable(deduped, payout=payout),
        "payout": float(payout),
        "warnings": _warnings(deduped, tests, resamples),
    }


def _warnings(
    rows: Sequence[Mapping[str, Any]],
    tests: int,
    resamples: int,
) -> List[str]:
    warnings = []
    minutes = len({(row["asset"], int(row["timestamp"] // 60)) for row in rows})
    if minutes < 300:
        warnings.append(
            f"only {minutes} independent asset-minutes; treat effects as indicative"
        )
    warnings.append(
        f"{tests} feature tests; at 5% about {round(tests * 0.05, 1)} false positives are expected"
    )
    if resamples <= 0:
        warnings.append("bootstrap disabled")
    return warnings


def _bucket_label(score: float) -> str:
    for upper in SCORE_BUCKETS:
        if score < upper:
            return f"<{upper:.2f}"
    return f">={SCORE_BUCKETS[-1]:.2f}"


def render_markdown(payload: Mapping[str, Any]) -> str:
    lines = [
        "# Event Feature Statistics",
        "",
        f"- Ledgers: {', '.join(payload['directories'])}",
        f"- Horizon: {payload['horizon_seconds']}s",
        f"- Candidates: {payload['candidates']}",
        f"- Independent observations (one per asset-minute): {payload['independent_observations']}",
        "",
        "| Feature | Coverage | n | Spearman | AUC(up) | 90% interval | Split half |",
        "|---|---:|---:|---:|---:|---|---|",
    ]
    for item in payload["feature_table"]:
        lines.append(
            f"| {item['feature']} | {item['coverage']:.2f} | {item['n']} | "
            f"{item['spearman']:+.3f} | {item['auc_up']:.3f} | "
            f"[{item['bootstrap_low']:+.3f}, {item['bootstrap_high']:+.3f}] | "
            f"{item['split_half_first']:+.2f} / {item['split_half_second']:+.2f} |"
        )
    lines += [
        "",
        "## Reliability (candidates with a direction)",
        "",
        "| Score bucket | Decided | Wins | Win rate | 95% interval |",
        "|---|---:|---:|---:|---|",
    ]
    for item in payload["reliability"]:
        lines.append(
            f"| {item['bucket']} | {item['decided']} | {item['wins']} | "
            f"{item['win_rate']} | [{item['low']:.3f}, {item['high']:.3f}] |"
        )
    for key, title in (
        ("by_reason", "By rejection reason"),
        ("by_event", "By event"),
        ("by_reading", "By reading"),
        ("by_level", "By martingale level"),
    ):
        lines += ["", f"## {title}", "", "| Key | Decided | Wins | Win rate | 95% interval |", "|---|---:|---:|---:|---|"]
        for label, item in payload[key].items():
            lines.append(
                f"| {label} | {item['decided']} | {item['wins']} | "
                f"{item['win_rate']} | [{item['low']:.3f}, {item['high']:.3f}] |"
            )
    lines += [
        "",
        "## Most probable segments",
        "",
        "| Segment | Decided | Wins | Win rate | 95% interval | EV (shrunk) | EV low |",
        "|---|---:|---:|---:|---|---:|---:|",
    ]
    for item in payload.get("most_probable", []):
        lines.append(
            f"| {item['segment']} | {item['decided']} | {item['wins']} | "
            f"{item['win_rate']:.3f} | "
            f"[{item['win_rate_low']:.3f}, {item['win_rate_high']:.3f}] | "
            f"{item['ev']:+.3f} | {item['ev_low']:+.3f} |"
        )
    if not payload.get("most_probable"):
        lines.append("| none with the minimum sample | | | | | | |")
    if payload["warnings"]:
        lines += ["", "## Warnings", ""]
        lines.extend(f"- {warning}" for warning in payload["warnings"])
    lines.append("")
    return "\n".join(lines)


__all__ = [
    "auc_up",
    "bootstrap_interval",
    "build_stats",
    "dedupe_per_asset_minute",
    "feature_table",
    "group_table",
    "load_ledger_rows",
    "most_probable",
    "reliability_table",
    "render_markdown",
    "segment_table",
    "spearman",
    "split_half",
]
