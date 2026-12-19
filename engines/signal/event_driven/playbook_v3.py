"""V3 playbook + scorecard builder and deterministic scorer.

Outcome-first workflow:
1. load event-level rows from the V6 dataset (grouped arms, broker/proxy labels),
2. screen causal features on discovery durations using grouped blocks and FDR,
3. select one stable feature per scorecard axis and derive monotonic bins/points,
4. calibrate total score -> win probability on discovery only (Beta-shrunk PAVA),
5. mine readable setup/veto rules and evaluate playbook families,
6. evaluate on the validation split (untouched) and freeze a hash-pinned bundle.

All economic thresholds use expected value (EV) per unit stake:
``EV = p_win * payout - p_loss`` with draws contributing zero.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import math
import os
import random
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .v6_features import (
    V6_FEATURE_SCHEMA_VERSION,
    feature_block,
)
from .v6_labels import LABEL_CONTRACT_VERSION, expected_value

PLAYBOOK_V3_SCHEMA_VERSION = "3.0.0"
SCORECARD_V3_SCHEMA_VERSION = "3.0.0"
BANDS_V3_SCHEMA_VERSION = "3.0.0"
BUNDLE_ID = "iq-event-playbook-v3"
SCORECARD_ID = "iq-scorecard-v3"
SIGNAL_GENERATION = "v6"
TOOL_VERSION = "v3-build-1"

AXES = ("context", "trigger", "structure", "volatility_session", "path_180s")
DEFAULT_EV_BANDS = (
    {
        "id": "ev_negative",
        "min_expected_value": -1.0,
        "admission": "deny",
        "cap": 1.0,
        "description": "Negative or unproven EV; do not take.",
    },
    {
        "id": "ev_positive_low",
        "min_expected_value": 0.0,
        "admission": "allow",
        "cap": 1.0,
        "description": "EV at or above zero; fixed base stake only.",
    },
    {
        "id": "ev_positive_mid",
        "min_expected_value": 0.03,
        "admission": "allow",
        "cap": 1.25,
        "description": "Positive EV with moderate margin; capped dynamic sizing allowed later.",
    },
    {
        "id": "ev_positive_high",
        "min_expected_value": 0.06,
        "admission": "allow",
        "cap": 1.5,
        "description": "Strong positive EV margin; capped sizing allowed later.",
    },
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(
        json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, path)


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def load_events(path: Path | str) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    with Path(path).open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                rows.append(row)
    return rows


def flatten_arm_rows(events: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Flatten event rows into arm rows while retaining event group identity."""

    out: List[Dict[str, Any]] = []
    for event in events:
        for arm in event.get("arms") or []:
            if not isinstance(arm, Mapping):
                continue
            features = arm.get("features")
            if not isinstance(features, Mapping):
                continue
            outcome = arm.get("outcome")
            if outcome not in ("win", "loss", "draw"):
                outcome = None
            out.append(
                {
                    "event_group_id": event.get("event_group_id"),
                    "asset": event.get("asset"),
                    "timestamp": event.get("timestamp"),
                    "session_day": event.get("session_day"),
                    "split": event.get("split"),
                    "event_id": event.get("event_id"),
                    "candidate_id": arm.get("candidate_id"),
                    "reading": arm.get("reading"),
                    "direction": arm.get("direction"),
                    "direction_code": arm.get("direction_code"),
                    "trigger_level": arm.get("trigger_level"),
                    "family_id": arm.get("family_id"),
                    "payout_rate": float(arm.get("payout_rate") or 0.86),
                    "entry_price": arm.get("entry_price"),
                    "features": {str(k): v for k, v in features.items()},
                    "outcome": outcome,
                    "label_source": arm.get("label_source"),
                    "net_return": (
                        arm.get("net_return")
                        if isinstance(arm.get("net_return"), (int, float))
                        else (
                            float(arm.get("payout_rate") or 0.86)
                            if outcome == "win"
                            else -1.0
                            if outcome == "loss"
                            else 0.0
                            if outcome == "draw"
                            else None
                        )
                    ),
                }
            )
    return out


def _finite(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        out = float(value)
        return out if math.isfinite(out) else None
    return None


def _normal_cdf(value: float) -> float:
    return 0.5 * (1.0 + math.erf(value / math.sqrt(2.0)))


def auc_score(pairs: Sequence[Tuple[float, int]]) -> Optional[float]:
    vals = [(float(p), int(y)) for p, y in pairs if math.isfinite(float(p)) and y in (0, 1)]
    if not vals:
        return None
    n1 = sum(y for _, y in vals)
    n0 = len(vals) - n1
    if n1 == 0 or n0 == 0:
        return None
    vals.sort(key=lambda item: item[0])
    rank_sum = 0.0
    pos = 0
    while pos < len(vals):
        q = pos + 1
        while q < len(vals) and vals[q][0] == vals[pos][0]:
            q += 1
        avg_rank = (pos + 1 + q) / 2.0
        for idx in range(pos, q):
            rank_sum += avg_rank * vals[idx][1]
        pos = q
    return (rank_sum - n1 * (n1 + 1) / 2.0) / (n1 * n0)


def auc_z(score: float, n1: int, n0: int) -> float:
    if n1 <= 0 or n0 <= 0:
        return 0.0
    u = score * n1 * n0
    mean = n1 * n0 / 2.0
    var = n1 * n0 * (n1 + n0 + 1) / 12.0
    if var <= 0:
        return 0.0
    return (u - mean) / math.sqrt(var)


def benjamini_hochberg(pvals: Sequence[float]) -> List[float]:
    n = len(pvals)
    if n == 0:
        return []
    order = sorted(range(n), key=lambda i: pvals[i])
    qvals = [0.0] * n
    running = 1.0
    for rank in range(n - 1, -1, -1):
        i = order[rank]
        value = pvals[i] * n / (rank + 1)
        running = min(running, value)
        qvals[i] = min(1.0, running)
    return qvals


def _discovery_blocks(rows: Sequence[Mapping[str, Any]], n_blocks: int = 3) -> Dict[Any, int]:
    events: Dict[Any, float] = {}
    for row in rows:
        gid = row.get("event_group_id")
        ts = _finite(row.get("timestamp"))
        if gid is not None and ts is not None:
            events.setdefault(gid, ts)
    if not events:
        return {}
    ordered = sorted(events.items(), key=lambda item: (item[1], str(item[0])))
    result: Dict[Any, int] = {}
    for idx, (gid, _ts) in enumerate(ordered):
        block = min(n_blocks - 1, int(idx * n_blocks / len(ordered)))
        result[gid] = block
    return result


NON_SCORE_FEATURE_PREFIXES = (
    "evt_event_id_",
    "evt_reading_",
    "evt_side_",
    "evt_trigger_",
)


def axis_for_feature(name: str) -> str:
    text = str(name)
    if text.startswith("walk_") or text.startswith("cc_path"):
        return "path_180s"
    if (
        text.startswith("cc_location")
        or text.startswith("cc_position")
        or text.startswith("cc_auction")
        or text.startswith("level_")
    ):
        return "context"
    if (
        text.startswith("cc_structure")
        or text.startswith("cc_short_term")
        or text.startswith("cc_breakout")
        or "breakout" in text
        or text.startswith("evt_event_roc")
        or text.startswith("evt_event_va_overlap")
        or text.startswith("evt_event_poc_migration")
    ):
        return "structure"
    if (
        text.startswith("cc_volatility")
        or text.startswith("cc_session")
        or text.startswith("cc_phase")
        or text.startswith("cc_weekday")
        or text.startswith("evt_event_atr")
        or text.startswith("evt_event_control")
        or text.startswith("evt_event_spell")
        or text.startswith("evt_event_range_3")
        or text.startswith("evt_event_elapsed")
    ):
        return "volatility_session"
    return "trigger"


def screen_features(
    discovery_rows: Sequence[Mapping[str, Any]],
    *,
    min_support: int = 60,
    min_blocks: int = 2,
    n_blocks: int = 3,
    min_class_count: int = 10,
    max_abs_effect_floor: float = 0.0,
) -> List[Dict[str, Any]]:
    """Rank causal features by discovery win-vs-loss separation with block stability."""

    decisive = [
        row
        for row in discovery_rows
        if row.get("outcome") in ("win", "loss")
        and isinstance(row.get("features"), Mapping)
    ]
    if not decisive:
        return []
    blocks = _discovery_blocks(decisive, n_blocks=n_blocks)
    all_names = sorted(
        {
            str(key)
            for row in decisive
            for key in row["features"].keys()
        }
    )
    results: List[Dict[str, Any]] = []
    for name in all_names:
        if name.startswith(NON_SCORE_FEATURE_PREFIXES):
            continue
        pairs: List[Tuple[float, int]] = []
        block_pairs: Dict[int, List[Tuple[float, int]]] = defaultdict(list)
        for row in decisive:
            value = _finite(row["features"].get(name))
            if value is None:
                continue
            y = 1 if row["outcome"] == "win" else 0
            pairs.append((value, y))
            block = blocks.get(row.get("event_group_id"))
            if block is not None:
                block_pairs[block].append((value, y))
        n_win = sum(y for _, y in pairs)
        n_loss = len(pairs) - n_win
        if len(pairs) < min_support or n_win < min_class_count or n_loss < min_class_count:
            continue
        auc = auc_score(pairs)
        if auc is None:
            continue
        effect = 2.0 * auc - 1.0
        if abs(effect) < max_abs_effect_floor:
            continue
        z = auc_z(auc, n_win, n_loss)
        p_value = max(0.0, min(1.0, 2.0 * (1.0 - _normal_cdf(abs(z)))))
        block_aucs: Dict[str, float] = {}
        same_sign_blocks = 0
        considered_blocks = 0
        direction = 1 if effect >= 0 else -1
        for block in sorted(block_pairs):
            bp = block_pairs[block]
            bw = sum(y for _, y in bp)
            bl = len(bp) - bw
            bauc = auc_score(bp) if len(bp) >= 15 and bw >= 3 and bl >= 3 else None
            if bauc is None:
                continue
            block_aucs[str(block)] = round(bauc, 6)
            considered_blocks += 1
            if (bauc - 0.5) * direction > 0:
                same_sign_blocks += 1
        stable = considered_blocks >= 1 and same_sign_blocks >= min(min_blocks, considered_blocks)
        results.append(
            {
                "feature": name,
                "block": feature_block(name),
                "axis": axis_for_feature(name),
                "n": len(pairs),
                "wins": n_win,
                "losses": n_loss,
                "auc": round(auc, 6),
                "effect_size": round(effect, 6),
                "higher_is_better": bool(effect >= 0),
                "z": round(z, 4),
                "p_value": p_value,
                "block_aucs": block_aucs,
                "same_sign_blocks": same_sign_blocks,
                "considered_blocks": considered_blocks,
                "stable": stable,
            }
        )
    if not results:
        return []
    qvals = benjamini_hochberg([item["p_value"] for item in results])
    for item, q in zip(results, qvals):
        item["q_value"] = round(q, 8)
        item["p_value"] = round(item["p_value"], 8)
    results.sort(
        key=lambda item: (
            not item["stable"],
            -abs(item["effect_size"]),
            item["q_value"],
            item["feature"],
        )
    )
    return results


def _pava_increasing(values: Sequence[float], weights: Sequence[float]) -> List[float]:
    """Weighted pool-adjacent-violators enforcing non-decreasing values."""

    blocks: List[List[Any]] = []  # [sum_weighted, sum_weight, start, end]
    for idx, (value, weight) in enumerate(zip(values, weights)):
        w = max(0.0, float(weight))
        sw = w * float(value)
        ww = w
        start = idx
        end = idx
        while blocks and blocks[-1][0] / max(blocks[-1][1], 1e-12) > sw / max(ww, 1e-12):
            prev = blocks.pop()
            sw += prev[0]
            ww += prev[1]
            start = prev[2]
        blocks.append([sw, ww, start, end])
    out = [0.0] * len(values)
    for sw, ww, start, end in blocks:
        avg = sw / ww if ww > 0 else 0.0
        for idx in range(start, end + 1):
            out[idx] = avg
    return out


def select_axes(
    discovery_rows: Sequence[Mapping[str, Any]],
    *,
    screening: Optional[Sequence[Mapping[str, Any]]] = None,
    min_support: int = 60,
    min_blocks: int = 2,
    min_abs_effect: float = 0.005,
) -> List[Dict[str, Any]]:
    if screening is None:
        screening = screen_features(
            discovery_rows, min_support=min_support, min_blocks=min_blocks
        )
    selected: List[Dict[str, Any]] = []
    for axis in AXES:
        candidates = [
            item
            for item in screening
            if item.get("axis") == axis
            and item.get("stable")
            and abs(float(item.get("effect_size") or 0.0)) >= float(min_abs_effect)
        ]
        if not candidates:
            continue
        candidates.sort(
            key=lambda item: (
                -abs(float(item.get("effect_size") or 0.0)),
                float(item.get("q_value") or 1.0),
                str(item.get("feature")),
            )
        )
        best = dict(candidates[0])
        effect = abs(float(best.get("effect_size") or 0.0))
        max_points = 1 if effect <= 0.03 else 2 if effect <= 0.08 else 3
        best["max_points"] = max_points
        selected.append(best)
    return selected


def _decisive_base_rate(rows: Sequence[Mapping[str, Any]]) -> float:
    wins = sum(1 for row in rows if row.get("outcome") == "win")
    losses = sum(1 for row in rows if row.get("outcome") == "loss")
    return wins / (wins + losses) if wins + losses else 0.5


def fit_scorecard(
    discovery_rows: Sequence[Mapping[str, Any]],
    axes_selected: Sequence[Mapping[str, Any]],
    *,
    prior_strength: float = 20.0,
) -> Dict[str, Any]:
    base_rate = _decisive_base_rate(discovery_rows)
    axes: List[Dict[str, Any]] = []
    for axis_info in axes_selected:
        feature = str(axis_info["feature"])
        orientation = bool(axis_info.get("higher_is_better", True))
        max_points = int(axis_info.get("max_points") or 1)
        values = sorted(
            value
            for row in discovery_rows
            for value in [_finite((row.get("features") or {}).get(feature))]
            if value is not None
        )
        if not values:
            continue
        edges: List[float] = []
        unique_values = sorted(set(values))
        if len(unique_values) >= 2:
            for quantile in (0.25, 0.5, 0.75):
                index = min(
                    len(values) - 1,
                    max(0, int(round(quantile * (len(values) - 1)))),
                )
                value = values[index]
                next_position = bisect.bisect_right(unique_values, value)
                if next_position >= len(unique_values):
                    continue
                # Place the cut between adjacent distinct observed values so
                # binary/categorical-disguised-as-numeric features actually
                # split instead of collapsing into one empty-sided bin.
                edge = round(
                    (value + unique_values[next_position]) / 2.0, 10
                )
                if edge not in edges:
                    edges.append(edge)
            edges.sort()
        bins: List[Dict[str, Any]] = []
        n_bins = len(edges) + 1
        for bin_index in range(n_bins):
            wins = losses = 0
            for row in discovery_rows:
                if row.get("outcome") not in ("win", "loss"):
                    continue
                value = _finite((row.get("features") or {}).get(feature))
                if value is None:
                    continue
                if bisect.bisect_right(edges, value) != bin_index:
                    continue
                if row.get("outcome") == "win":
                    wins += 1
                else:
                    losses += 1
            n = wins + losses
            smoothed = (wins + prior_strength * base_rate) / (n + prior_strength) if n else base_rate
            bins.append(
                {
                    "bin": bin_index,
                    "wins": wins,
                    "losses": losses,
                    "support": n,
                    "raw_win_rate": round(wins / n, 6) if n else None,
                    "smoothed_probability": round(smoothed, 6),
                }
            )
        probs = [b["smoothed_probability"] for b in bins]
        weights = [max(1.0, float(b["support"])) for b in bins]
        if orientation:
            fitted = _pava_increasing(probs, weights)
        else:
            fitted = list(reversed(_pava_increasing(list(reversed(probs)), list(reversed(weights)))))
        lo = min(fitted) if fitted else base_rate
        hi = max(fitted) if fitted else base_rate
        for bin_info, prob in zip(bins, fitted):
            bin_info["monotonic_probability"] = round(prob, 6)
            if hi - lo > 1e-12:
                points = int(round((prob - lo) / (hi - lo) * max_points))
            else:
                points = 0
            bin_info["points"] = max(0, min(max_points, points))
        # Ensure points are monotonic in the favorable direction after integer rounding.
        for idx in range(1, len(bins)):
            if orientation:
                bins[idx]["points"] = max(bins[idx]["points"], bins[idx - 1]["points"])
            else:
                bins[idx]["points"] = min(bins[idx]["points"], bins[idx - 1]["points"])
        axes.append(
            {
                "axis": str(axis_info.get("axis") or axis_for_feature(feature)),
                "feature": feature,
                "feature_block": feature_block(feature),
                "orientation": "higher_is_better" if orientation else "lower_is_better",
                "higher_is_better": orientation,
                "max_points": max_points,
                "thresholds": edges,
                "bins": bins,
                "missing_points": 0,
                "screening": {
                    "n": axis_info.get("n"),
                    "auc": axis_info.get("auc"),
                    "effect_size": axis_info.get("effect_size"),
                    "p_value": axis_info.get("p_value"),
                    "q_value": axis_info.get("q_value"),
                    "same_sign_blocks": axis_info.get("same_sign_blocks"),
                },
            }
        )
    total_max = sum(int(axis["max_points"]) for axis in axes)
    # Calibrate total score -> probability on discovery arms only.
    totals: List[Tuple[int, int, int]] = []
    wins_by_total: Counter = Counter()
    losses_by_total: Counter = Counter()
    probe = {"axes": axes}
    for row in discovery_rows:
        if row.get("outcome") not in ("win", "loss"):
            continue
        total = 0
        for axis in axes:
            value = _finite((row.get("features") or {}).get(axis["feature"]))
            if value is None:
                total += int(axis.get("missing_points") or 0)
                continue
            idx = bisect.bisect_right(axis["thresholds"], value)
            idx = max(0, min(len(axis["bins"]) - 1, idx))
            total += int(axis["bins"][idx]["points"])
        totals.append((total, 1 if row["outcome"] == "win" else 0, 0))
        if row["outcome"] == "win":
            wins_by_total[total] += 1
        else:
            losses_by_total[total] += 1
    prob_by_total: List[float] = []
    weights: List[float] = []
    for total in range(total_max + 1):
        wins = wins_by_total.get(total, 0)
        losses = losses_by_total.get(total, 0)
        n = wins + losses
        smoothed = (wins + prior_strength * base_rate) / (n + prior_strength) if n else base_rate
        prob_by_total.append(smoothed)
        weights.append(max(1.0, float(n)) if n else 1.0)
    calibrated = _pava_increasing(prob_by_total, weights)
    calibrated = [max(0.02, min(0.98, value)) for value in calibrated]
    total_to_probability = {
        str(total): round(calibrated[total], 6) for total in range(total_max + 1)
    }
    return {
        "schema_version": SCORECARD_V3_SCHEMA_VERSION,
        "scorecard_id": SCORECARD_ID,
        "signal_generation": SIGNAL_GENERATION,
        "feature_schema_version": V6_FEATURE_SCHEMA_VERSION,
        "axes": axes,
        "total_max_points": total_max,
        "missing_value_policy": "zero_axis_points",
        "calibration": {
            "method": "beta_shrunk_pava_total_score",
            "fit_split": "discovery",
            "base_win_rate": round(base_rate, 6),
            "prior_strength": float(prior_strength),
            "total_to_probability": total_to_probability,
            "probability_clip": [0.02, 0.98],
            "note": "Probability is decisive-win probability (draws excluded from fit); EV applies payout and draw neutrality.",
        },
    }


def score_arm(
    scorecard: Mapping[str, Any],
    features: Mapping[str, Any],
    payout_rate: float,
    *,
    bands: Optional[Sequence[Mapping[str, Any]]] = None,
    require_production_evidence: bool = False,
    evidence_status: Optional[str] = None,
) -> Dict[str, Any]:
    components: List[Dict[str, Any]] = []
    total = 0
    for axis in scorecard.get("axes") or []:
        feature = str(axis.get("feature") or "")
        value = _finite((features or {}).get(feature))
        if value is None:
            points = int(axis.get("missing_points") or 0)
            components.append(
                {
                    "axis": axis.get("axis"),
                    "feature": feature,
                    "value": None,
                    "bin": None,
                    "points": points,
                    "missing": True,
                }
            )
            total += points
            continue
        idx = bisect.bisect_right(axis.get("thresholds") or [], value)
        bins = axis.get("bins") or []
        idx = max(0, min(len(bins) - 1, idx))
        points = int(bins[idx].get("points", 0)) if bins else 0
        components.append(
            {
                "axis": axis.get("axis"),
                "feature": feature,
                "value": value,
                "bin": idx,
                "points": points,
                "missing": False,
                "bin_support": bins[idx].get("support") if bins else None,
            }
        )
        total += points
    max_points = int(scorecard.get("total_max_points") or 0)
    total = max(0, total)
    prob_table = (scorecard.get("calibration") or {}).get("total_to_probability") or {}
    key = str(min(total, max_points))
    if key in prob_table:
        probability = float(prob_table[key])
    else:
        probability = float((scorecard.get("calibration") or {}).get("base_win_rate") or 0.5)
    ev = expected_value(probability, float(payout_rate))
    band = classify_ev_band(ev, bands or DEFAULT_EV_BANDS)
    admission = band.get("admission", "deny")
    if require_production_evidence and evidence_status not in ("holdout_positive",):
        admission = "deny"
    return {
        "score": total,
        "max_score": max_points,
        "probability": round(probability, 6),
        "payout_rate": float(payout_rate),
        "expected_value": round(ev, 6),
        "band": band.get("id"),
        "band_cap": band.get("cap"),
        "admission": admission,
        "axes": components,
    }


def classify_ev_band(
    ev: float, bands: Sequence[Mapping[str, Any]]
) -> Dict[str, Any]:
    ordered = sorted(
        bands,
        key=lambda item: float(item.get("min_expected_value", -1e9)),
    )
    selected = ordered[0] if ordered else {"id": "ev_negative", "admission": "deny", "cap": 1.0}
    for band in ordered:
        if float(ev) >= float(band.get("min_expected_value", 0.0)):
            selected = band
    return dict(selected)


def _bootstrap_ev(
    rows: Sequence[Mapping[str, Any]],
    *,
    n_boot: int = 400,
    seed: int = 42,
    lower_pct: float = 5.0,
) -> Dict[str, Any]:
    if not rows:
        return {"n": 0, "effective_events": 0, "ev_mean": None, "ev_lower": None, "ev_upper": None}
    grouped: Dict[Any, List[float]] = defaultdict(list)
    for row in rows:
        value = _finite(row.get("net_return"))
        if value is None:
            continue
        grouped[row.get("event_group_id")].append(value)
    events = [values for _, values in sorted(grouped.items(), key=lambda item: str(item[0]))]
    flat = [value for values in events for value in values]
    if not flat:
        return {"n": 0, "effective_events": 0, "ev_mean": None, "ev_lower": None, "ev_upper": None}
    rng = random.Random(seed)
    samples: List[float] = []
    if events:
        for _ in range(max(50, int(n_boot))):
            total = 0.0
            count = 0
            for _ in range(len(events)):
                chosen = events[rng.randrange(len(events))]
                total += sum(chosen)
                count += len(chosen)
            samples.append(total / count if count else 0.0)
        samples.sort()
        lower = samples[int(len(samples) * lower_pct / 100.0)]
        upper = samples[min(len(samples) - 1, int(len(samples) * (100.0 - lower_pct) / 100.0))]
    else:
        lower = upper = None
    return {
        "n_arms": len(rows),
        "n": len(flat),
        "effective_events": len(events),
        "ev_mean": round(sum(flat) / len(flat), 6),
        "ev_lower": round(lower, 6) if lower is not None else None,
        "ev_upper": round(upper, 6) if upper is not None else None,
    }


def outcome_metrics(
    rows: Sequence[Mapping[str, Any]],
    *,
    bootstrap: bool = True,
) -> Dict[str, Any]:
    wins = sum(1 for row in rows if row.get("outcome") == "win")
    losses = sum(1 for row in rows if row.get("outcome") == "loss")
    draws = sum(1 for row in rows if row.get("outcome") == "draw")
    decisive = wins + losses
    metrics: Dict[str, Any] = {
        "arms": len(rows),
        "wins": wins,
        "losses": losses,
        "draws": draws,
        "win_rate": round(wins / decisive, 6) if decisive else None,
        "events": len({row.get("event_group_id") for row in rows}),
    }
    if bootstrap:
        metrics.update(_bootstrap_ev(rows))
    else:
        returns = [
            float(row["net_return"])
            for row in rows
            if _finite(row.get("net_return")) is not None
        ]
        metrics["ev_mean"] = round(sum(returns) / len(returns), 6) if returns else None
    return metrics


def _select_validation_events(
    validation_rows: Sequence[Mapping[str, Any]],
    scorecard: Mapping[str, Any],
    bands: Sequence[Mapping[str, Any]],
    *,
    payout_override: Optional[Mapping[str, float]] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    scored: List[Dict[str, Any]] = []
    by_event: Dict[Any, List[Dict[str, Any]]] = defaultdict(list)
    for row in validation_rows:
        payout = (
            float(payout_override.get(str(row.get("asset"))))
            if payout_override and str(row.get("asset")) in payout_override
            else float(row.get("payout_rate") or 0.86)
        )
        result = score_arm(scorecard, row.get("features") or {}, payout, bands=bands)
        entry = dict(row)
        entry["_score"] = result
        scored.append(entry)
        by_event[row.get("event_group_id")].append(entry)
    taken: List[Dict[str, Any]] = []
    for gid, items in by_event.items():
        if not items:
            continue
        if any(item["outcome"] not in ("win", "loss", "draw") for item in items):
            continue
        ranked = sorted(
            items,
            key=lambda item: (
                float(item["_score"].get("expected_value") or -9.0),
                float(item["_score"].get("probability") or 0.0),
                str(item.get("candidate_id")),
            ),
            reverse=True,
        )
        best = ranked[0]
        if best["_score"].get("admission") == "allow":
            taken.append(best)
    return scored, taken


def _scorecard_metrics(
    rows: Sequence[Mapping[str, Any]],
    scorecard: Mapping[str, Any],
    bands: Sequence[Mapping[str, Any]],
    *,
    split_name: str,
) -> Dict[str, Any]:
    if not rows:
        return {
            "split": split_name,
            "events": 0,
            "arms": 0,
            "note": "no labelled rows in split",
        }
    scored, taken = _select_validation_events(rows, scorecard, bands)
    arm_metrics = outcome_metrics(scored)
    taken_metrics = outcome_metrics(taken) if taken else {
        "arms": 0,
        "events": 0,
        "ev_mean": None,
        "ev_lower": None,
        "ev_upper": None,
    }
    decisive_pairs: List[Tuple[float, int]] = []
    brier_pairs: List[Tuple[float, float]] = []
    for row in scored:
        if row.get("outcome") in ("win", "loss"):
            y = 1 if row["outcome"] == "win" else 0
            p = float(row["_score"].get("probability") or 0.5)
            decisive_pairs.append((p, y))
            brier_pairs.append((p, float(y)))
    auc = auc_score(decisive_pairs)
    brier = (
        sum((p - y) ** 2 for p, y in brier_pairs) / len(brier_pairs)
        if brier_pairs
        else None
    )
    # Reliability summary by predicted probability quintiles.
    bins: List[Dict[str, Any]] = []
    if decisive_pairs:
        ordered = sorted(decisive_pairs, key=lambda item: item[0])
        n = len(ordered)
        for i in range(5):
            start = int(i * n / 5)
            end = int((i + 1) * n / 5)
            chunk = ordered[start:end]
            if not chunk:
                continue
            bins.append(
                {
                    "bin": i,
                    "n": len(chunk),
                    "mean_predicted_probability": round(
                        sum(p for p, _ in chunk) / len(chunk), 6
                    ),
                    "realized_win_rate": round(
                        sum(y for _, y in chunk) / len(chunk), 6
                    ),
                }
            )
    band_counts: Counter = Counter()
    for row in scored:
        band_counts[str(row["_score"].get("band"))] += 1
    return {
        "split": split_name,
        "events": arm_metrics.get("events"),
        "arms": arm_metrics.get("arms"),
        "wins": arm_metrics.get("wins"),
        "losses": arm_metrics.get("losses"),
        "draws": arm_metrics.get("draws"),
        "win_rate": arm_metrics.get("win_rate"),
        "arm_ev": {
            "mean": arm_metrics.get("ev_mean"),
            "lower": arm_metrics.get("ev_lower"),
            "upper": arm_metrics.get("ev_upper"),
            "effective_events": arm_metrics.get("effective_events"),
        },
        "selected_per_event": {
            "events_taken": taken_metrics.get("events", 0),
            "arms_taken": taken_metrics.get("arms", 0),
            "wins": taken_metrics.get("wins", 0),
            "losses": taken_metrics.get("losses", 0),
            "draws": taken_metrics.get("draws", 0),
            "ev_mean": taken_metrics.get("ev_mean"),
            "ev_lower": taken_metrics.get("ev_lower"),
            "ev_upper": taken_metrics.get("ev_upper"),
        },
        "auc": round(auc, 6) if auc is not None else None,
        "brier": round(brier, 6) if brier is not None else None,
        "calibration_bins": bins,
        "band_counts": dict(band_counts),
    }


def _mine_rules(
    discovery_rows: Sequence[Mapping[str, Any]],
    validation_rows: Sequence[Mapping[str, Any]],
    screening: Sequence[Mapping[str, Any]],
    *,
    max_rules_per_side: int = 4,
    min_support: int = 100,
    min_events: int = 50,
    max_features: int = 12,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    feature_candidates = [item["feature"] for item in screening[:max_features]]
    candidate_rules: List[Dict[str, Any]] = []
    for name in feature_candidates:
        values = sorted(
            value
            for row in discovery_rows
            if row.get("outcome") in ("win", "loss")
            for value in [_finite((row.get("features") or {}).get(name))]
            if value is not None
        )
        if len(values) < min_support:
            continue
        for q in (0.2, 0.8):
            threshold = round(values[int(q * (len(values) - 1))], 8)
            for op in (">=", "<="):
                selected = [
                    row
                    for row in discovery_rows
                    if row.get("outcome") in ("win", "loss", "draw")
                    and _finite((row.get("features") or {}).get(name)) is not None
                    and (
                        float(row["features"][name]) >= threshold
                        if op == ">="
                        else float(row["features"][name]) <= threshold
                    )
                ]
                if len(selected) < min_support:
                    continue
                events = {row.get("event_group_id") for row in selected}
                if len(events) < min_events:
                    continue
                metrics = outcome_metrics(selected, bootstrap=False)
                ev = metrics.get("ev_mean")
                if ev is None:
                    continue
                candidate_rules.append(
                    {
                        "feature": name,
                        "op": op,
                        "threshold": threshold,
                        "discovery": metrics,
                        "validation": None,
                        "_score": float(ev),
                    }
                )
    candidate_rules.sort(
        key=lambda item: (item["_score"], item["discovery"].get("arms", 0)),
        reverse=True,
    )
    positives = candidate_rules[:max_rules_per_side]
    negatives = sorted(candidate_rules, key=lambda item: item["_score"])[:max_rules_per_side]
    selected_ids = {
        (item["feature"], item["op"], item["threshold"])
        for item in positives + negatives
    }
    for rule in candidate_rules:
        key = (rule["feature"], rule["op"], rule["threshold"])
        if key not in selected_ids:
            continue
        val_rows = [
            row
            for row in validation_rows
            if _finite((row.get("features") or {}).get(rule["feature"])) is not None
            and (
                float(row["features"][rule["feature"]]) >= rule["threshold"]
                if rule["op"] == ">="
                else float(row["features"][rule["feature"]]) <= rule["threshold"]
            )
        ]
        rule["validation"] = outcome_metrics(val_rows) if val_rows else {
            "arms": 0,
            "events": 0,
            "ev_mean": None,
            "ev_lower": None,
            "ev_upper": None,
            "note": "no validation rows",
        }
        rule.pop("_score", None)

    def _decorate(rule: Dict[str, Any], side: str, index: int) -> Dict[str, Any]:
        val = rule.get("validation") or {}
        disc = rule.get("discovery") or {}
        val_events = int(val.get("events") or 0)
        val_lower = val.get("ev_lower")
        disc_mean = disc.get("ev_mean")
        if val_events < 50 or val_lower is None:
            status = "watch"
        elif side == "setup":
            status = "production" if (float(val_lower) > 0 and float(disc_mean or 0) > 0) else "excluded"
        else:
            status = "excluded" if (float(val_lower) <= 0 or float(val.get("ev_mean") or 0) <= 0) else "watch"
        return {
            "rule_id": f"v3-{side}-{index}",
            "kind": side,
            "condition": {
                "feature": rule["feature"],
                "op": rule["op"],
                "threshold": rule["threshold"],
            },
            "discovery": rule["discovery"],
            "validation": rule["validation"],
            "status": status,
        }

    setup_rules = [
        _decorate(rule, "setup", idx + 1)
        for idx, rule in enumerate(positives)
        if float((rule.get("discovery") or {}).get("ev_mean") or -9) > 0
    ]
    veto_rules = [
        _decorate(rule, "veto", idx + 1)
        for idx, rule in enumerate(negatives)
        if float((rule.get("discovery") or {}).get("ev_mean") or 0) < 0
    ]
    return setup_rules, veto_rules


def _family_metrics(
    discovery_rows: Sequence[Mapping[str, Any]],
    validation_rows: Sequence[Mapping[str, Any]],
    *,
    min_validation_events: int = 100,
) -> List[Dict[str, Any]]:
    families = sorted(
        {
            str(row.get("family_id") or "")
            for row in list(discovery_rows) + list(validation_rows)
            if row.get("family_id")
        }
    )
    output: List[Dict[str, Any]] = []
    for family in families:
        disc = [row for row in discovery_rows if str(row.get("family_id")) == family]
        val = [row for row in validation_rows if str(row.get("family_id")) == family]
        disc_m = outcome_metrics(disc)
        val_m = outcome_metrics(val) if val else {
            "arms": 0,
            "events": 0,
            "ev_mean": None,
            "ev_lower": None,
            "ev_upper": None,
            "note": "no validation rows",
        }
        disc_ev = disc_m.get("ev_mean")
        val_ev = val_m.get("ev_mean")
        val_lower = val_m.get("ev_lower")
        val_events = int(val_m.get("events") or 0)
        if val_events >= min_validation_events and val_lower is not None and float(val_lower) > 0 and float(disc_ev or 0) > 0:
            status = "production"
        elif val_events >= min_validation_events and float(val_ev or 0) <= 0:
            status = "excluded"
        else:
            status = "watch"
        output.append(
            {
                "family_id": family,
                "event_id": disc[0].get("event_id") if disc else (val[0].get("event_id") if val else None),
                "reading": disc[0].get("reading") if disc else (val[0].get("reading") if val else None),
                "status": status,
                "discovery": disc_m,
                "validation": val_m,
            }
        )
    return output


def _match_rule(condition: Mapping[str, Any], features: Mapping[str, Any]) -> bool:
    value = _finite((features or {}).get(str(condition.get("feature") or "")))
    if value is None:
        return False
    threshold = float(condition.get("threshold") or 0.0)
    return value >= threshold if condition.get("op") == ">=" else value <= threshold


def evaluate_playbook(
    playbook: Mapping[str, Any],
    scorecard: Mapping[str, Any],
    bands: Sequence[Mapping[str, Any]],
    features: Mapping[str, Any],
    payout_rate: float,
    *,
    require_production_evidence: bool = False,
    evidence_status: Optional[str] = None,
) -> Dict[str, Any]:
    scored = score_arm(
        scorecard,
        features,
        payout_rate,
        bands=bands,
        require_production_evidence=require_production_evidence,
        evidence_status=evidence_status,
    )
    setup_matches = [
        rule.get("rule_id")
        for rule in playbook.get("setup_rules") or []
        if rule.get("status") == "production"
        and _match_rule(rule.get("condition") or {}, features)
    ]
    veto_matches = [
        rule.get("rule_id")
        for rule in playbook.get("veto_rules") or []
        if rule.get("status") == "production"
        and _match_rule(rule.get("condition") or {}, features)
    ]
    result = dict(scored)
    result.update(
        {
            "setup_rules_matched": setup_matches,
            "veto_rules_matched": veto_matches,
            "vetoed": bool(veto_matches),
        }
    )
    if veto_matches:
        result["admission"] = "deny"
    return result


def build_playbook_v3(
    *,
    dataset_path: Path | str,
    bundle_dir: Path | str,
    report_dir: Optional[Path | str] = None,
    min_support: int = 60,
    min_blocks: int = 2,
    min_validation_events: int = 100,
    min_selected_validation_events: int = 50,
    min_filter_coverage: float = 0.05,
) -> Dict[str, Any]:
    dataset_path = Path(dataset_path)
    bundle_path = Path(bundle_dir)
    events = load_events(dataset_path)
    rows = flatten_arm_rows(events)
    discovery = [
        row
        for row in rows
        if row.get("split") == "discovery" and row.get("outcome") in ("win", "loss", "draw")
    ]
    validation = [
        row
        for row in rows
        if row.get("split") == "validation" and row.get("outcome") in ("win", "loss", "draw")
    ]
    screening = screen_features(
        discovery, min_support=min_support, min_blocks=min_blocks
    )
    axes_selected = select_axes(
        discovery,
        screening=screening,
        min_support=min_support,
        min_blocks=min_blocks,
    )
    scorecard = fit_scorecard(discovery, axes_selected)
    bands = {
        "schema_version": BANDS_V3_SCHEMA_VERSION,
        "bands_id": "iq-ev-bands-v3",
        "note": "EV bands use EV per unit stake; admission requires positive EV and evidence gate.",
        "reference_payout": 0.86,
        "bands": list(DEFAULT_EV_BANDS),
    }
    setup_rules, veto_rules = _mine_rules(
        discovery, validation, screening
    )
    families = _family_metrics(
        discovery, validation, min_validation_events=min_validation_events
    )
    discovery_metrics = _scorecard_metrics(
        discovery, scorecard, DEFAULT_EV_BANDS, split_name="discovery"
    )
    validation_metrics = _scorecard_metrics(
        validation, scorecard, DEFAULT_EV_BANDS, split_name="validation"
    )
    discovery_days = sorted({str(row.get("session_day")) for row in discovery})
    validation_days = sorted({str(row.get("session_day")) for row in validation})
    # Validation evidence gates.
    selected_val = validation_metrics.get("selected_per_event") or {}
    gates = {
        "discovery_present": bool(discovery),
        "validation_present": bool(validation),
        "discovery_days": len(discovery_days),
        "validation_days": len(validation_days),
        "validation_events_gate": int(validation_metrics.get("events") or 0) >= min_validation_events,
        "selected_validation_events_gate": int(selected_val.get("events_taken") or 0) >= min_selected_validation_events,
        "validation_selected_ev_positive": bool(selected_val.get("ev_mean") is not None and float(selected_val["ev_mean"]) > 0),
        "validation_selected_ev_lower_positive": bool(selected_val.get("ev_lower") is not None and float(selected_val["ev_lower"]) > 0),
        "validation_auc_gate": bool(
            validation_metrics.get("auc") is not None
            and float(validation_metrics.get("auc")) >= 0.55
        ),
        "fdr_screened_features": sum(1 for item in screening if item.get("stable")),
    }
    production_ready = all(
        bool(gates.get(key))
        for key in (
            "discovery_present",
            "validation_present",
            "validation_events_gate",
            "selected_validation_events_gate",
            "validation_selected_ev_positive",
            "validation_selected_ev_lower_positive",
            "validation_auc_gate",
        )
    )
    if not validation:
        evidence_status = "discovery_only"
    elif production_ready:
        evidence_status = "holdout_positive"
    elif int(validation_metrics.get("events") or 0) < min_validation_events:
        evidence_status = "insufficient_validation"
    else:
        evidence_status = "validation_failed"

    dataset_meta = {
        "dataset_path": str(dataset_path),
        "dataset_sha256": _sha256(dataset_path),
        "dataset_schema_version": events[0].get("dataset_schema_version") if events else None,
        "feature_schema_version": V6_FEATURE_SCHEMA_VERSION,
        "label_contract_version": LABEL_CONTRACT_VERSION,
        "split": {
            "discovery_days": discovery_days,
            "validation_days": validation_days,
        },
    }
    playbook = {
        "schema_version": PLAYBOOK_V3_SCHEMA_VERSION,
        "playbook_id": BUNDLE_ID,
        "signal_generation": SIGNAL_GENERATION,
        "feature_schema_version": V6_FEATURE_SCHEMA_VERSION,
        "label_contract_version": LABEL_CONTRACT_VERSION,
        "created_at": _now_iso(),
        "families": families,
        "setup_rules": setup_rules,
        "veto_rules": veto_rules,
        "source_dataset": dataset_meta,
        "evidence_status": evidence_status,
        "production_ready": production_ready,
        "notes": [
            "Families/rules/scorecard are derived from discovery outcomes and evaluated once on untouched validation.",
            "Accessory/proxy labels are compared against broker outcomes in the dataset report; linked trades use broker truth.",
            "No asset calibration is stored in this shared bundle; later manual/trained heads calibrate on this source of truth.",
        ],
    }
    scorecard["source_dataset"] = dataset_meta
    scorecard["evidence_status"] = evidence_status
    scorecard["evaluation"] = {
        "discovery": discovery_metrics,
        "validation": validation_metrics,
        "discovery_screening_top": screening[:20],
        "discovery_screening_count": len(screening),
        "selected_axes": [
            {
                "axis": axis.get("axis"),
                "feature": axis.get("feature"),
                "max_points": axis.get("max_points"),
            }
            for axis in scorecard.get("axes") or []
        ],
    }
    # Worked example from validation (or discovery) first labelled arm.
    worked_source = validation[0] if validation else (discovery[0] if discovery else None)
    worked_example = {
        "schema_version": 1,
        "note": "Worked example uses the causal features of one recorded arm; no outcome is used by scoring.",
        "example_split": worked_source.get("split") if worked_source else None,
        "asset": worked_source.get("asset") if worked_source else None,
        "event_group_id": worked_source.get("event_group_id") if worked_source else None,
        "arm": {
            key: worked_source.get(key)
            for key in (
                "candidate_id",
                "reading",
                "direction",
                "trigger_level",
                "family_id",
                "payout_rate",
                "outcome",
                "label_source",
            )
        }
        if worked_source
        else {},
        "axis_features": {
            axis.get("feature"): (worked_source.get("features") or {}).get(axis.get("feature"))
            for axis in scorecard.get("axes") or []
        }
        if worked_source
        else {},
        "score": evaluate_playbook(
            playbook,
            scorecard,
            DEFAULT_EV_BANDS,
            worked_source.get("features") or {},
            float(worked_source.get("payout_rate") or 0.86),
            require_production_evidence=False,
            evidence_status=evidence_status,
        )
        if worked_source
        else {},
    }
    # Resolve evidence-dependent admission only when production evidence exists;
    # the example above reports raw EV/band and evidence status separately.
    worked_example["score"]["governance_admission"] = (
        "allow" if production_ready and worked_example["score"].get("admission") == "allow" else "deny"
    )
    _write_json(bundle_path / "playbook.json", playbook)
    _write_json(bundle_path / "scorecard.json", scorecard)
    _write_json(bundle_path / "bands.json", bands)
    _write_json(bundle_path / "examples" / "worked_example.json", worked_example)
    files = {
        "playbook.json": _sha256(bundle_path / "playbook.json"),
        "scorecard.json": _sha256(bundle_path / "scorecard.json"),
        "bands.json": _sha256(bundle_path / "bands.json"),
        "examples/worked_example.json": _sha256(
            bundle_path / "examples" / "worked_example.json"
        ),
    }
    manifest = {
        "schema_version": PLAYBOOK_V3_SCHEMA_VERSION,
        "bundle_id": BUNDLE_ID,
        "signal_generation": SIGNAL_GENERATION,
        "feature_schema_version": V6_FEATURE_SCHEMA_VERSION,
        "label_contract_version": LABEL_CONTRACT_VERSION,
        "created_at": _now_iso(),
        "tool_version": TOOL_VERSION,
        "files": files,
        "source_dataset": dataset_meta,
        "split": dataset_meta["split"],
        "counts": {
            "discovery_events": len({r["event_group_id"] for r in discovery}),
            "validation_events": len({r["event_group_id"] for r in validation}),
            "discovery_arms": len(discovery),
            "validation_arms": len(validation),
            "features_screened": len(screening),
            "stable_features": sum(1 for item in screening if item.get("stable")),
            "axes": len(scorecard.get("axes") or []),
        },
        "gates": gates,
        "evidence_status": evidence_status,
        "production_ready": production_ready,
        "promotion": {
            "status": "approved" if production_ready else "rejected",
            "note": "Production activation requires untouched forward validation with positive EV lower bound; this bundle is not auto-activated.",
        },
        "validation": {
            "discovery": discovery_metrics,
            "validation": validation_metrics,
        },
    }
    _write_json(bundle_path / "manifest.json", manifest)
    report = {
        "schema_version": 1,
        "generated_at": _now_iso(),
        "bundle_dir": str(bundle_path),
        "manifest": manifest,
        "screening": screening,
        "selected_axes": axes_selected,
        "playbook": playbook,
        "scorecard": scorecard,
        "bands": bands,
    }
    if report_dir is not None:
        rp = Path(report_dir)
        rp.mkdir(parents=True, exist_ok=True)
        _write_json(rp / "v3_playbook_scorecard_report.json", report)
        lines = [
            "# V3 Playbook + Scorecard Report",
            "",
            f"- Evidence status: `{evidence_status}`",
            f"- Production ready: `{production_ready}`",
            f"- Dataset: `{dataset_meta['dataset_path']}` (`{dataset_meta['dataset_sha256']}`)",
            f"- Discovery days: {discovery_days}",
            f"- Validation days: {validation_days}",
            f"- Discovery events/arms: {manifest['counts']['discovery_events']} / {manifest['counts']['discovery_arms']}",
            f"- Validation events/arms: {manifest['counts']['validation_events']} / {manifest['counts']['validation_arms']}",
            f"- Features screened/stable: {manifest['counts']['features_screened']} / {manifest['counts']['stable_features']}",
            f"- Scorecard axes: {len(scorecard.get('axes') or [])}",
            "",
            "## Validation gates",
            "",
        ]
        for key, value in gates.items():
            lines.append(f"- `{key}`: {value}")
        lines.extend(["", "## Scorecard axes", ""])
        for axis in scorecard.get("axes") or []:
            lines.append(
                f"- **{axis.get('axis')}**: `{axis.get('feature')}` "
                f"({axis.get('orientation')}, max_points={axis.get('max_points')}, "
                f"AUC={axis.get('screening', {}).get('auc')}, "
                f"effect={axis.get('screening', {}).get('effect_size')}, "
                f"q={axis.get('screening', {}).get('q_value')})"
            )
        lines.extend(["", "## Validation metrics", ""])
        lines.append(
            "```json\n"
            + json.dumps(validation_metrics, indent=2, sort_keys=True)
            + "\n```"
        )
        (rp / "v3_playbook_scorecard_report.md").write_text(
            "\n".join(lines) + "\n", encoding="utf-8"
        )
    return {
        "bundle_dir": str(bundle_path),
        "manifest": manifest,
        "evidence_status": evidence_status,
        "production_ready": production_ready,
        "gates": gates,
        "axes": len(scorecard.get("axes") or []),
        "families": len(families),
        "setup_rules": len(setup_rules),
        "veto_rules": len(veto_rules),
    }


def load_bundle(bundle_dir: Path | str) -> Dict[str, Any]:
    path = Path(bundle_dir)
    manifest = _read_json(path / "manifest.json")
    if not manifest:
        raise ValueError(f"missing or invalid manifest: {path / 'manifest.json'}")
    playbook = _read_json(path / "playbook.json")
    scorecard = _read_json(path / "scorecard.json")
    bands_doc = _read_json(path / "bands.json")
    if not playbook or not scorecard or not bands_doc:
        raise ValueError("bundle is missing playbook.json/scorecard.json/bands.json")
    return {
        "path": path,
        "manifest": manifest,
        "playbook": playbook,
        "scorecard": scorecard,
        "bands": bands_doc,
    }


def verify_bundle(bundle_dir: Path | str) -> Dict[str, Any]:
    path = Path(bundle_dir)
    issues: List[str] = []
    manifest = _read_json(path / "manifest.json")
    if not manifest:
        return {"ok": False, "issues": ["missing manifest.json"], "path": str(path)}
    for rel, expected in (manifest.get("files") or {}).items():
        target = path / rel
        if not target.is_file():
            issues.append(f"missing file: {rel}")
        elif _sha256(target) != expected:
            issues.append(f"sha256 mismatch: {rel}")
    for required in ("playbook.json", "scorecard.json", "bands.json", "examples/worked_example.json"):
        if required not in (manifest.get("files") or {}):
            issues.append(f"manifest missing file hash: {required}")
    if manifest.get("schema_version") != PLAYBOOK_V3_SCHEMA_VERSION:
        issues.append(f"unexpected schema_version: {manifest.get('schema_version')}")
    return {"ok": not issues, "issues": issues, "path": str(path), "manifest": manifest}


__all__ = [
    "AXES",
    "BANDS_V3_SCHEMA_VERSION",
    "BUNDLE_ID",
    "DEFAULT_EV_BANDS",
    "PLAYBOOK_V3_SCHEMA_VERSION",
    "SCORECARD_ID",
    "SCORECARD_V3_SCHEMA_VERSION",
    "SIGNAL_GENERATION",
    "TOOL_VERSION",
    "auc_score",
    "build_playbook_v3",
    "classify_ev_band",
    "evaluate_playbook",
    "flatten_arm_rows",
    "load_bundle",
    "load_events",
    "outcome_metrics",
    "score_arm",
    "screen_features",
    "select_axes",
    "verify_bundle",
]
