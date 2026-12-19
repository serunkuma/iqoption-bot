"""V6 tick-replay simulation, benchmarks, and asset-neutral v3 candidate builder.

Consumes the source-aware replay dataset from ``v6_tick_replay`` and provides:
* deterministic scoring of frozen bundles over live/synthetic replay rows,
* per-asset/day/provenance metrics with grouped block bootstrap intervals,
* asset-neutral feature screening with block, asset, and source stability,
* weighted scorecard calibration and frozen candidate bundle construction.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import random
import zlib
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from .playbook_v3 import (
    AXES,
    BANDS_V3_SCHEMA_VERSION,
    DEFAULT_EV_BANDS,
    PLAYBOOK_V3_SCHEMA_VERSION,
    SCORECARD_V3_SCHEMA_VERSION,
    SIGNAL_GENERATION,
    axis_for_feature,
    benjamini_hochberg,
    classify_ev_band,
    load_bundle,
    verify_bundle,
)
from .v6_features import V6_FEATURE_SCHEMA_VERSION, feature_block
from .v6_labels import LABEL_CONTRACT_VERSION
from .v6_tick_replay import (
    ACTIVE_CATALOG_SYMBOLS,
    AUXILIARY_SYMBOLS,
    LIVE_PROVENANCE,
    SYNTHETIC_PROVENANCE,
)

SIMULATION_SCHEMA_VERSION = "1.0.0"
DEFAULT_EV_BANDS_V3 = [dict(item) for item in DEFAULT_EV_BANDS]

META_COLUMNS: Tuple[str, ...] = (
    "asset",
    "provenance",
    "session_day",
    "timestamp",
    "minute_index",
    "event_group_id",
    "candidate_id",
    "family_id",
    "payout_rate",
    "outcome",
    "label_source",
    "net_return",
    "label_price",
    "label_timestamp",
    "label_expiry",
    "proxy_outcome",
    "proxy_missing",
    "direction",
    "direction_code",
    "reading",
    "event_id",
    "trigger_level",
    "entry_price",
    "auxiliary",
    "active_catalog",
    "pip_size",
    "label_contract_version",
    "feature_schema_version",
)

SCORE_META_COLUMNS: Tuple[str, ...] = (
    "asset",
    "provenance",
    "session_day",
    "timestamp",
    "event_group_id",
    "candidate_id",
    "family_id",
    "payout_rate",
    "outcome",
    "net_return",
    "auxiliary",
    "active_catalog",
    "direction",
    "direction_code",
    "complete_event",
    "score",
    "probability",
    "expected_value",
    "band",
    "band_cap",
    "admission",
    "vetoed",
)

NON_SCORE_FEATURE_PREFIXES: Tuple[str, ...] = (
    "evt_event_id_",
    "evt_reading_",
    "evt_side_",
    "evt_trigger_",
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


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating,)):
        v = float(value)
        return v if math.isfinite(v) else None
    if isinstance(value, (np.bool_,)):
        return bool(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (datetime, Path)):
        return str(value)
    return value


@dataclass(frozen=True)
class SimulationPolicy:
    min_support: int = 200
    min_class: int = 20
    min_block_support: int = 120
    min_block_class: int = 12
    n_blocks: int = 5
    min_blocks_same_sign: int = 3
    min_asset_support: int = 100
    min_asset_class: int = 12
    min_assets_considered: int = 6
    min_asset_same_sign_ratio: float = 0.65
    min_source_support: int = 200
    min_source_class: int = 20
    fdr_alpha: float = 0.05
    min_abs_effect: float = 0.005
    prior_strength: float = 20.0
    bootstrap_reps: int = 200
    bootstrap_lower_pct: float = 5.0
    min_validation_events: int = 200
    min_selected_validation_events: int = 50
    min_validation_events_per_asset: int = 100
    min_sufficient_assets: int = 10
    min_positive_assets: int = 1
    auc_gate: float = 0.55
    max_rules_per_side: int = 4
    rule_min_support: int = 100
    rule_min_events: int = 50
    rule_min_validation_events: int = 50

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": SIMULATION_SCHEMA_VERSION,
            **{k: getattr(self, k) for k in self.__dataclass_fields__},
        }


# ---------------------------------------------------------------------------
# Feature / scoring helpers
# ---------------------------------------------------------------------------


def feature_columns(df: Any) -> List[str]:
    return [
        str(c)
        for c in df.columns
        if str(c) not in META_COLUMNS
        and not str(c).startswith("_")
        and str(c) != "complete_event"
    ]


def _numeric_frame(df: Any, columns: Sequence[str]) -> None:
    import pandas as pd

    for col in columns:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce").astype("float32")


def _bands_list(bands_doc: Any) -> List[Dict[str, Any]]:
    if isinstance(bands_doc, Mapping):
        raw = bands_doc.get("bands")
        if isinstance(raw, Sequence):
            return [dict(item) for item in raw]
    if isinstance(bands_doc, Sequence):
        return [dict(item) for item in bands_doc]
    return [dict(item) for item in DEFAULT_EV_BANDS_V3]


def _complete_event_mask(scored: Any) -> Any:
    valid = scored["outcome"].isin(["win", "loss", "draw"])
    grouped = scored.groupby("event_group_id", sort=False)["outcome"]
    total = grouped.transform("size")
    labelled = valid.groupby(scored["event_group_id"]).transform("sum")
    return valid & (total >= 2) & (labelled == total)


def score_frame_with_bundle(df: Any, bundle: Mapping[str, Any]) -> Any:
    """Score every arm row through a frozen bundle and return compact metadata."""

    import pandas as pd

    scorecard = bundle.get("scorecard") or {}
    playbook = bundle.get("playbook") or {}
    bands = _bands_list(bundle.get("bands") or {})
    n = len(df)
    total = np.zeros(n, dtype=np.int32)
    for axis in scorecard.get("axes") or []:
        feature = str(axis.get("feature") or "")
        points = np.array(
            [int(item.get("points", 0)) for item in (axis.get("bins") or [])],
            dtype=np.int32,
        )
        if points.size == 0 or feature not in df.columns:
            total += int(axis.get("missing_points", 0) or 0)
            continue
        thresholds = np.array(
            [float(value) for value in (axis.get("thresholds") or [])],
            dtype=np.float64,
        )
        values = df[feature].to_numpy(dtype=np.float64, copy=False)
        finite = np.isfinite(values)
        axis_points = np.full(n, int(axis.get("missing_points", 0) or 0), dtype=np.int32)
        if thresholds.size:
            indices = np.searchsorted(thresholds, values[finite], side="right")
        else:
            indices = np.zeros(int(finite.sum()), dtype=np.int64)
        indices = np.clip(indices, 0, points.size - 1)
        axis_points[finite] = points[indices]
        total += axis_points
    max_points = int(scorecard.get("total_max_points") or total.max(initial=0))
    total = np.clip(total, 0, max_points)
    calibration = scorecard.get("calibration") or {}
    prob_table = calibration.get("total_to_probability") or {}
    base_probability = float(calibration.get("base_win_rate") or 0.5)
    probs = np.full(max_points + 1, base_probability, dtype=np.float64)
    for key, value in prob_table.items():
        try:
            idx = int(key)
        except (TypeError, ValueError):
            continue
        if 0 <= idx <= max_points:
            probs[idx] = float(value)
    probability = probs[total]
    payout = df["payout_rate"].to_numpy(dtype=np.float64, copy=False)
    expected_value = probability * payout - (1.0 - probability)

    ordered_bands = sorted(
        bands, key=lambda item: float(item.get("min_expected_value", -1e9))
    )
    thresholds = np.array(
        [float(item.get("min_expected_value", -1e9)) for item in ordered_bands],
        dtype=np.float64,
    )
    band_indices = np.searchsorted(thresholds, expected_value, side="right") - 1
    band_indices = np.clip(band_indices, 0, max(0, len(ordered_bands) - 1))
    band_ids = np.array(
        [str(item.get("id") or "unknown") for item in ordered_bands], dtype=object
    )[band_indices]
    band_caps = np.array(
        [float(item.get("cap", 1.0)) for item in ordered_bands], dtype=np.float64
    )[band_indices]
    admissions = np.array(
        [str(item.get("admission") or "deny") for item in ordered_bands], dtype=object
    )[band_indices]

    vetoed = np.zeros(n, dtype=bool)
    for rule in playbook.get("veto_rules") or []:
        if rule.get("status") != "production":
            continue
        condition = rule.get("condition") or {}
        feature = str(condition.get("feature") or "")
        if feature not in df.columns:
            continue
        values = df[feature].to_numpy(dtype=np.float64, copy=False)
        finite = np.isfinite(values)
        threshold = float(condition.get("threshold") or 0.0)
        matched = finite & (
            values >= threshold if condition.get("op") == ">=" else values <= threshold
        )
        vetoed |= matched
    admissions = np.where(vetoed, "deny", admissions)

    complete = _complete_event_mask(df)
    out = df.loc[:, [c for c in SCORE_META_COLUMNS if c in df.columns]].copy()
    out["complete_event"] = complete.to_numpy(dtype=bool)
    out["score"] = total
    out["probability"] = probability.astype(np.float64)
    out["expected_value"] = expected_value.astype(np.float64)
    out["band"] = band_ids
    out["band_cap"] = band_caps
    out["admission"] = admissions
    out["vetoed"] = vetoed
    return out


def _block_keys(frame: Any) -> Any:
    import pandas as pd

    bucket = (frame["timestamp"].to_numpy(dtype=np.float64) // 900.0).astype(np.int64)
    return (
        frame["asset"].astype(str).to_numpy()
        + "|"
        + frame["provenance"].astype(str).to_numpy()
        + "|"
        + frame["session_day"].astype(str).to_numpy()
        + "|"
        + pd.Series(bucket).astype(str).to_numpy()
    )


def _bootstrap_mean(
    values: np.ndarray,
    blocks: np.ndarray,
    *,
    n_boot: int,
    lower_pct: float,
    seed_text: str,
) -> Tuple[Optional[float], Optional[float]]:
    values = np.asarray(values, dtype=np.float64)
    finite = np.isfinite(values)
    values = values[finite]
    blocks = np.asarray(blocks)[finite]
    if values.size == 0:
        return None, None
    if n_boot <= 0 or values.size == 1:
        m = float(np.mean(values))
        return m, m
    group = {}
    for value, block in zip(values, blocks):
        entry = group.get(block)
        if entry is None:
            group[block] = [float(value), 1]
        else:
            entry[0] += float(value)
            entry[1] += 1
    if not group:
        return None, None
    sums = np.array([entry[0] for entry in group.values()], dtype=np.float64)
    counts = np.array([entry[1] for entry in group.values()], dtype=np.float64)
    nb = sums.size
    rng = np.random.default_rng(zlib.crc32(seed_text.encode("utf-8")) & 0xFFFFFFFF)
    samples = np.empty(int(n_boot), dtype=np.float64)
    for i in range(int(n_boot)):
        idx = rng.integers(0, nb, size=nb)
        denom = float(np.sum(counts[idx]))
        samples[i] = float(np.sum(sums[idx]) / denom) if denom else 0.0
    lower = float(np.percentile(samples, lower_pct))
    upper = float(np.percentile(samples, 100.0 - lower_pct))
    return lower, upper


def _auc_and_brier(frame: Any) -> Tuple[Optional[float], Optional[float]]:
    if "probability" not in getattr(frame, "columns", ()):
        return None, None
    sub = frame[frame["outcome"].isin(["win", "loss"])]
    if len(sub) == 0:
        return None, None
    y = (sub["outcome"] == "win").to_numpy(dtype=np.int8)
    p = sub["probability"].to_numpy(dtype=np.float64)
    brier = float(np.mean((p - y) ** 2)) if len(y) else None
    if len(np.unique(y)) < 2:
        return None, brier
    try:
        from sklearn.metrics import roc_auc_score

        auc = float(roc_auc_score(y, p))
    except Exception:
        # Fallback rank AUC.
        order = np.argsort(p, kind="mergesort")
        sorted_p = p[order]
        ranks = np.empty(len(p), dtype=np.float64)
        pos = 0
        while pos < len(p):
            end = pos + 1
            while end < len(p) and sorted_p[end] == sorted_p[pos]:
                end += 1
            ranks[order[pos:end]] = (pos + 1 + end) / 2.0
            pos = end
        n1 = float(np.sum(y))
        n0 = float(len(y) - n1)
        if n1 == 0 or n0 == 0:
            return None, brier
        auc = float((np.sum(ranks[y == 1]) - n1 * (n1 + 1) / 2.0) / (n1 * n0))
    return auc, brier


def calibration_bins(frame: Any) -> List[Dict[str, Any]]:
    if "probability" not in getattr(frame, "columns", ()):
        return []
    sub = frame[frame["outcome"].isin(["win", "loss"])]
    if len(sub) == 0:
        return []
    order = np.argsort(sub["probability"].to_numpy(dtype=np.float64), kind="mergesort")
    p = sub["probability"].to_numpy(dtype=np.float64)[order]
    y = (sub["outcome"].to_numpy() == "win").astype(np.float64)[order]
    n = len(p)
    bins: List[Dict[str, Any]] = []
    for i in range(5):
        start = int(i * n / 5)
        end = int((i + 1) * n / 5)
        if end <= start:
            continue
        bins.append(
            {
                "bin": i,
                "n": int(end - start),
                "mean_predicted_probability": round(float(np.mean(p[start:end])), 6),
                "realized_win_rate": round(float(np.mean(y[start:end])), 6),
            }
        )
    return bins


def outcome_summary(
    frame: Any,
    *,
    policy: SimulationPolicy,
    seed_text: str = "summary",
    n_boot: Optional[int] = None,
) -> Dict[str, Any]:
    if frame is None or len(frame) == 0:
        return {
            "arms": 0,
            "events": 0,
            "wins": 0,
            "losses": 0,
            "draws": 0,
            "win_rate": None,
            "ev_mean": None,
            "ev_lower": None,
            "ev_upper": None,
            "auc": None,
            "brier": None,
            "calibration_bins": [],
        }
    wins = int((frame["outcome"] == "win").sum())
    losses = int((frame["outcome"] == "loss").sum())
    draws = int((frame["outcome"] == "draw").sum())
    decisive = wins + losses
    net = frame["net_return"].to_numpy(dtype=np.float64, copy=False)
    blocks = _block_keys(frame)
    reps = policy.bootstrap_reps if n_boot is None else int(n_boot)
    lower, upper = _bootstrap_mean(
        net,
        blocks,
        n_boot=reps,
        lower_pct=policy.bootstrap_lower_pct,
        seed_text=seed_text,
    )
    auc, brier = _auc_and_brier(frame)
    return {
        "arms": int(len(frame)),
        "events": int(frame["event_group_id"].nunique()),
        "wins": wins,
        "losses": losses,
        "draws": draws,
        "win_rate": round(wins / decisive, 6) if decisive else None,
        "ev_mean": round(float(np.mean(net)), 6) if len(net) else None,
        "ev_lower": round(lower, 6) if lower is not None else None,
        "ev_upper": round(upper, 6) if upper is not None else None,
        "auc": round(auc, 6) if auc is not None else None,
        "brier": round(brier, 6) if brier is not None else None,
        "calibration_bins": calibration_bins(frame),
    }


def _select_best(complete: Any) -> Any:
    if complete is None or len(complete) == 0:
        return complete
    allowed = complete[complete["admission"] == "allow"]
    if len(allowed) == 0:
        return allowed
    ordered = allowed.sort_values(
        ["expected_value", "probability", "candidate_id"],
        ascending=[False, False, True],
        kind="mergesort",
    )
    return ordered.drop_duplicates("event_group_id", keep="first")


def _simple_mean(frame: Any) -> Optional[float]:
    if frame is None or len(frame) == 0:
        return None
    values = frame["net_return"].to_numpy(dtype=np.float64, copy=False)
    values = values[np.isfinite(values)]
    return round(float(np.mean(values)), 6) if len(values) else None


def band_metrics(frame: Any) -> Dict[str, Any]:
    if frame is None or len(frame) == 0:
        return {}
    out: Dict[str, Any] = {}
    for band, group in frame.groupby("band", sort=True):
        wins = int((group["outcome"] == "win").sum())
        losses = int((group["outcome"] == "loss").sum())
        draws = int((group["outcome"] == "draw").sum())
        decisive = wins + losses
        out[str(band)] = {
            "arms": int(len(group)),
            "events": int(group["event_group_id"].nunique()),
            "wins": wins,
            "losses": losses,
            "draws": draws,
            "win_rate": round(wins / decisive, 6) if decisive else None,
            "ev_mean": _simple_mean(group),
        }
    return out


def _asset_view_summary(
    asset_scored: Any,
    *,
    policy: SimulationPolicy,
    seed_prefix: str,
    n_boot: int,
) -> Dict[str, Any]:
    complete = asset_scored[asset_scored["complete_event"]]
    selected = _select_best(complete)
    base = outcome_summary(
        complete, policy=policy, seed_text=f"{seed_prefix}:base", n_boot=n_boot
    )
    sel = outcome_summary(
        selected, policy=policy, seed_text=f"{seed_prefix}:selected", n_boot=n_boot
    )
    events = int(asset_scored["event_group_id"].nunique())
    complete_events = int(complete["event_group_id"].nunique())
    sufficient = complete_events >= int(policy.min_validation_events_per_asset)
    return {
        "asset": str(asset_scored["asset"].iloc[0]) if len(asset_scored) else "",
        "auxiliary": bool(asset_scored["auxiliary"].iloc[0])
        if len(asset_scored)
        else False,
        "active_catalog": bool(asset_scored["active_catalog"].iloc[0])
        if len(asset_scored)
        else False,
        "events_total": events,
        "complete_events": complete_events,
        "arms_labelled": int(base["arms"]),
        "selected_events": int(sel["events"]),
        "selected_arms": int(sel["arms"]),
        "sample_status": "sufficient" if sufficient else "insufficient_sample",
        "base": base,
        "selected": sel,
        "auc": base["auc"],
        "brier": base["brier"],
        "selected_ev_mean": sel["ev_mean"],
        "selected_ev_lower": sel["ev_lower"],
        "selected_ev_upper": sel["ev_upper"],
        "selected_positive": bool(
            sel["ev_mean"] is not None and float(sel["ev_mean"]) > 0
        ),
        "selected_lower_positive": bool(
            sel["ev_lower"] is not None and float(sel["ev_lower"]) > 0
        ),
    }


def evaluate_split(
    scored: Any,
    *,
    label: str,
    policy: SimulationPolicy,
    seed_prefix: str = "view",
    per_asset: bool = True,
    n_boot: Optional[int] = None,
) -> Dict[str, Any]:
    """Evaluate one scored view with complete-event selection and block CIs."""

    if scored is None or len(scored) == 0:
        return {
            "label": label,
            "events_total": 0,
            "arms_total": 0,
            "note": "no rows in view",
        }
    reps = int(policy.bootstrap_reps if n_boot is None else n_boot)
    complete = scored[scored["complete_event"]]
    selected = _select_best(complete)
    base = outcome_summary(
        complete, policy=policy, seed_text=f"{seed_prefix}:{label}:base", n_boot=reps
    )
    selected_summary = outcome_summary(
        selected,
        policy=policy,
        seed_text=f"{seed_prefix}:{label}:selected",
        n_boot=reps,
    )
    events_total = int(scored["event_group_id"].nunique())
    complete_events = int(complete["event_group_id"].nunique())
    # Simple baselines.
    always_call = complete[complete["direction"] == "CALL"]
    always_put = complete[complete["direction"] == "PUT"]
    event_means = (
        complete.groupby("event_group_id", sort=False)["net_return"].mean()
        if len(complete)
        else None
    )
    baselines = {
        "always_call_ev_mean": _simple_mean(always_call),
        "always_put_ev_mean": _simple_mean(always_put),
        "take_all_arms_ev_mean": _simple_mean(complete),
        "random_arm_ev_mean": round(float(event_means.mean()), 6)
        if event_means is not None and len(event_means)
        else None,
        "selected_ev_mean": _simple_mean(selected),
    }
    result: Dict[str, Any] = {
        "label": label,
        "events_total": events_total,
        "arms_total": int(len(scored)),
        "complete_events": complete_events,
        "labelled_arms": int(base["arms"]),
        "selected_events": int(selected_summary["events"]),
        "selection_rate": round(
            selected_summary["events"] / complete_events, 6
        )
        if complete_events
        else None,
        "base_arms": base,
        "selected_per_event": selected_summary,
        "baselines": baselines,
        "band_counts": {
            str(k): int(v)
            for k, v in Counter(scored["band"].astype(str)).items()
        },
        "band_metrics": band_metrics(complete),
    }
    assets = sorted(str(v) for v in scored["asset"].dropna().unique())
    by_asset: Dict[str, Any] = {}
    asset_summaries: List[Dict[str, Any]] = []
    if per_asset:
        asset_reps = min(reps, 120)
        for asset in assets:
            sub = scored[scored["asset"] == asset]
            summary = _asset_view_summary(
                sub,
                policy=policy,
                seed_prefix=f"{seed_prefix}:{label}:{asset}",
                n_boot=asset_reps,
            )
            by_asset[asset] = summary
            asset_summaries.append(summary)
    active_assets = [item for item in asset_summaries if item.get("active_catalog")]
    sufficient = [item for item in active_assets if item["sample_status"] == "sufficient"]
    insufficient = [item for item in active_assets if item["sample_status"] != "sufficient"]

    def _macro(pool: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
        if not pool:
            return {"assets": 0}
        aucs = [item["auc"] for item in pool if item.get("auc") is not None]
        evs = [
            item["selected_ev_mean"]
            for item in pool
            if item.get("selected_ev_mean") is not None
        ]
        bases = [
            item["base"].get("ev_mean")
            for item in pool
            if item.get("base", {}).get("ev_mean") is not None
        ]
        return {
            "assets": len(pool),
            "macro_auc": round(float(np.mean(aucs)), 6) if aucs else None,
            "macro_base_ev_mean": round(float(np.mean(bases)), 6) if bases else None,
            "macro_selected_ev_mean": round(float(np.mean(evs)), 6) if evs else None,
            "assets_with_selected_events": sum(
                1 for item in pool if item["selected_events"] > 0
            ),
            "assets_positive_ev": sum(
                1 for item in pool if item["selected_positive"]
            ),
            "assets_positive_ci": sum(
                1 for item in pool if item["selected_lower_positive"]
            ),
        }

    result["by_asset"] = by_asset
    result["macro"] = {
        "active_assets": len(active_assets),
        "sufficient_assets": len(sufficient),
        "insufficient_assets": sorted(item["asset"] for item in insufficient),
        "sufficient": _macro(sufficient),
        "all_active": _macro(active_assets),
    }
    return result


# ---------------------------------------------------------------------------
# Screening and scorecard fitting
# ---------------------------------------------------------------------------


def _normal_abs_p(z_value: float) -> float:
    return max(0.0, min(1.0, math.erfc(abs(z_value) / math.sqrt(2.0))))


def _fast_auc(y: np.ndarray, x: np.ndarray) -> Optional[float]:
    if y.size == 0:
        return None
    n1 = int(np.sum(y))
    n0 = int(y.size - n1)
    if n1 == 0 or n0 == 0:
        return None
    try:
        from sklearn.metrics import roc_auc_score

        return float(roc_auc_score(y, x))
    except Exception:
        order = np.argsort(x, kind="mergesort")
        xs = x[order]
        ranks = np.empty(x.size, dtype=np.float64)
        pos = 0
        while pos < x.size:
            end = pos + 1
            while end < x.size and xs[end] == xs[pos]:
                end += 1
            ranks[order[pos:end]] = (pos + 1 + end) / 2.0
            pos = end
        ys = y[order]
        return float((np.sum(ranks[ys == 1]) - n1 * (n1 + 1) / 2.0) / (n1 * n0))


def screen_features_df(
    discovery: Any,
    *,
    feature_names: Sequence[str],
    policy: SimulationPolicy,
    require_source_consistency: bool = False,
) -> List[Dict[str, Any]]:
    """Vectorized discovery-only feature screen with stability checks."""

    cols = [
        c
        for c in feature_names
        if not str(c).startswith(NON_SCORE_FEATURE_PREFIXES)
        and c in discovery.columns
    ]
    dec = discovery[discovery["outcome"].isin(["win", "loss"])]
    if len(dec) == 0:
        return []
    y = (dec["outcome"] == "win").to_numpy(dtype=np.int8)
    # Chronological blocks by event timestamp.
    events = (
        dec.loc[:, ["event_group_id", "timestamp"]]
        .drop_duplicates("event_group_id")
        .sort_values(["timestamp", "event_group_id"], kind="mergesort")
    )
    n_events = len(events)
    block_map = {}
    for index, gid in enumerate(events["event_group_id"].astype(str).tolist()):
        block_map[gid] = min(
            policy.n_blocks - 1, int(index * policy.n_blocks / max(1, n_events))
        )
    blocks = dec["event_group_id"].astype(str).map(block_map).to_numpy(dtype=np.int64)
    block_masks = [blocks == b for b in range(policy.n_blocks)]
    # Asset groups with enough overall support.
    asset_values = dec["asset"].astype(str).to_numpy()
    asset_groups: Dict[str, np.ndarray] = {}
    for asset in sorted(set(asset_values.tolist())):
        idx = np.where(asset_values == asset)[0]
        if idx.size < policy.min_asset_support:
            continue
        y_a = y[idx]
        if int(y_a.sum()) < policy.min_asset_class or int(idx.size - y_a.sum()) < policy.min_asset_class:
            continue
        asset_groups[asset] = idx
    source_values = dec["provenance"].astype(str).to_numpy()
    source_groups: Dict[str, np.ndarray] = {}
    if require_source_consistency:
        for source in sorted(set(source_values.tolist())):
            idx = np.where(source_values == source)[0]
            if idx.size < policy.min_source_support:
                continue
            y_s = y[idx]
            if int(y_s.sum()) < policy.min_source_class or int(idx.size - y_s.sum()) < policy.min_source_class:
                continue
            source_groups[source] = idx

    rows: List[Dict[str, Any]] = []
    for name in cols:
        try:
            values = dec[name].to_numpy(dtype=np.float64, copy=False)
        except (TypeError, ValueError):
            values = dec[name].to_numpy(dtype=np.float64, copy=True)
        finite = np.isfinite(values)
        n = int(finite.sum())
        if n < policy.min_support:
            continue
        y_f = y[finite]
        n1 = int(y_f.sum())
        n0 = int(n - n1)
        if n1 < policy.min_class or n0 < policy.min_class:
            continue
        x_f = values[finite]
        auc = _fast_auc(y_f, x_f)
        if auc is None:
            continue
        effect = 2.0 * auc - 1.0
        direction = 1 if effect >= 0 else -1
        u = auc * n1 * n0
        mean_u = n1 * n0 / 2.0
        var_u = n1 * n0 * (n1 + n0 + 1) / 12.0
        z = (u - mean_u) / math.sqrt(var_u) if var_u > 0 else 0.0
        p_value = _normal_abs_p(z)
        block_aucs: Dict[str, float] = {}
        same_sign_blocks = 0
        considered_blocks = 0
        asset_aucs: Dict[str, float] = {}
        same_sign_assets = 0
        source_aucs: Dict[str, float] = {}
        same_sign_sources = 0
        if abs(effect) >= policy.min_abs_effect:
            for b_index, b_mask in enumerate(block_masks):
                mask = finite & b_mask
                n_b = int(mask.sum())
                if n_b < policy.min_block_support:
                    continue
                y_b = y[mask]
                n1b = int(y_b.sum())
                if n1b < policy.min_block_class or n_b - n1b < policy.min_block_class:
                    continue
                b_auc = _fast_auc(y_b, values[mask])
                if b_auc is None:
                    continue
                block_aucs[str(b_index)] = round(b_auc, 6)
                considered_blocks += 1
                if (b_auc - 0.5) * direction > 0:
                    same_sign_blocks += 1
            for asset, idx in asset_groups.items():
                vals_a = values[idx]
                mask_a = np.isfinite(vals_a)
                if int(mask_a.sum()) < policy.min_asset_support:
                    continue
                y_a = y[idx][mask_a]
                n1a = int(y_a.sum())
                if n1a < policy.min_asset_class or int(mask_a.sum()) - n1a < policy.min_asset_class:
                    continue
                a_auc = _fast_auc(y_a, vals_a[mask_a])
                if a_auc is None:
                    continue
                asset_aucs[asset] = round(a_auc, 6)
                if (a_auc - 0.5) * direction > 0:
                    same_sign_assets += 1
            for source, idx in source_groups.items():
                vals_s = values[idx]
                mask_s = np.isfinite(vals_s)
                if int(mask_s.sum()) < policy.min_source_support:
                    continue
                y_s = y[idx][mask_s]
                n1s = int(y_s.sum())
                if n1s < policy.min_source_class or int(mask_s.sum()) - n1s < policy.min_source_class:
                    continue
                s_auc = _fast_auc(y_s, vals_s[mask_s])
                if s_auc is None:
                    continue
                source_aucs[source] = round(s_auc, 6)
                if (s_auc - 0.5) * direction > 0:
                    same_sign_sources += 1
        considered_assets = len(asset_aucs)
        asset_ratio = (
            same_sign_assets / considered_assets if considered_assets else 0.0
        )
        source_ok = True
        if require_source_consistency:
            source_ok = considered_assets >= 0 and (
                len(source_aucs) < 2 or same_sign_sources == len(source_aucs)
            )
        blocks_ok = (
            considered_blocks >= 1
            and same_sign_blocks >= min(policy.min_blocks_same_sign, considered_blocks)
        )
        assets_ok = (
            considered_assets >= policy.min_assets_considered
            and asset_ratio >= policy.min_asset_same_sign_ratio
        )
        stable = bool(
            abs(effect) >= policy.min_abs_effect
            and blocks_ok
            and assets_ok
            and source_ok
        )
        rows.append(
            {
                "feature": name,
                "block": feature_block(name),
                "axis": axis_for_feature(name),
                "n": n,
                "wins": n1,
                "losses": n0,
                "auc": round(auc, 6),
                "effect_size": round(effect, 6),
                "higher_is_better": bool(effect >= 0),
                "z": round(z, 4),
                "p_value": round(p_value, 10),
                "block_aucs": block_aucs,
                "same_sign_blocks": same_sign_blocks,
                "considered_blocks": considered_blocks,
                "asset_aucs": asset_aucs,
                "same_sign_assets": same_sign_assets,
                "considered_assets": considered_assets,
                "asset_same_sign_ratio": round(asset_ratio, 6),
                "source_aucs": source_aucs,
                "same_sign_sources": same_sign_sources,
                "considered_sources": len(source_aucs),
                "source_consistent": source_ok,
                "stable": stable,
            }
        )
    if rows:
        qvals = benjamini_hochberg([float(item["p_value"]) for item in rows])
        for item, q in zip(rows, qvals):
            item["q_value"] = round(float(q), 10)
            if float(q) > policy.fdr_alpha:
                item["stable"] = False
    rows.sort(
        key=lambda item: (
            not item["stable"],
            -abs(float(item["effect_size"])),
            float(item["q_value"]),
            str(item["feature"]),
        )
    )
    return rows


def select_axes_from_screening(
    screening: Sequence[Mapping[str, Any]],
    *,
    min_abs_effect: float = 0.005,
) -> List[Dict[str, Any]]:
    selected: List[Dict[str, Any]] = []
    for axis in AXES:
        candidates = [
            item
            for item in screening
            if item.get("axis") == axis
            and item.get("stable")
            and abs(float(item.get("effect_size") or 0.0)) >= min_abs_effect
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
        best["max_points"] = 1 if effect <= 0.03 else 2 if effect <= 0.08 else 3
        selected.append(best)
    return selected


def _pava_increasing(values: Sequence[float], weights: Sequence[float]) -> List[float]:
    blocks: List[List[float]] = []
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
            start = int(prev[2])
        blocks.append([sw, ww, start, end])
    out = [0.0] * len(values)
    for sw, ww, start, end in blocks:
        avg = sw / ww if ww > 0 else 0.0
        for idx in range(int(start), int(end) + 1):
            out[idx] = avg
    return out


def _asset_balanced_weights(df: Any) -> np.ndarray:
    counts = df["asset"].astype(str).value_counts().to_dict()
    n = len(df)
    n_assets = max(1, len(counts))
    weights = np.empty(n, dtype=np.float64)
    for i, asset in enumerate(df["asset"].astype(str).tolist()):
        counts_asset = max(1, int(counts.get(asset, 1)))
        weights[i] = n / (n_assets * counts_asset)
    return weights


def fit_scorecard_df(
    discovery: Any,
    axes_selected: Sequence[Mapping[str, Any]],
    *,
    policy: SimulationPolicy,
    bundle_id: str,
) -> Dict[str, Any]:
    """Weighted monotonic scorecard fitted on discovery only."""

    if "_weight" not in discovery.columns:
        weights_all = _asset_balanced_weights(discovery)
    else:
        weights_all = discovery["_weight"].to_numpy(dtype=np.float64, copy=False)
    dec_mask = discovery["outcome"].isin(["win", "loss"]).to_numpy()
    y_all = (discovery["outcome"] == "win").to_numpy(dtype=np.float64)
    weights = weights_all[dec_mask]
    y = y_all[dec_mask]
    total_weight = float(np.sum(weights)) if len(weights) else 0.0
    base_rate = float(np.sum(weights * y) / total_weight) if total_weight > 0 else 0.5
    dec = discovery.loc[dec_mask]
    axes: List[Dict[str, Any]] = []
    for info in axes_selected:
        feature = str(info["feature"])
        orientation = bool(info.get("higher_is_better", True))
        max_points = int(info.get("max_points") or 1)
        if feature not in dec.columns:
            continue
        values = dec[feature].to_numpy(dtype=np.float64, copy=False)
        finite = np.isfinite(values)
        observed = np.sort(values[finite])
        if observed.size == 0:
            continue
        edges: List[float] = []
        unique_vals = np.unique(observed)
        if unique_vals.size >= 2:
            for quantile in (0.25, 0.5, 0.75):
                index = min(
                    observed.size - 1,
                    max(0, int(round(quantile * (observed.size - 1)))),
                )
                value = float(observed[index])
                pos = int(np.searchsorted(unique_vals, value, side="right"))
                if pos >= unique_vals.size:
                    continue
                edge = round((value + float(unique_vals[pos])) / 2.0, 10)
                if edge not in edges:
                    edges.append(edge)
            edges.sort()
        n_bins = len(edges) + 1
        indices = (
            np.searchsorted(np.asarray(edges, dtype=np.float64), values, side="right")
            if edges
            else np.zeros(len(values), dtype=np.int64)
        )
        bins: List[Dict[str, Any]] = []
        for bin_index in range(n_bins):
            mask = finite & (indices == bin_index)
            w_f = weights[mask]
            y_f = y[mask]
            w_wins = float(np.sum(w_f * y_f))
            w_n = float(np.sum(w_f))
            raw_support = int(mask.sum())
            w_losses = max(0.0, w_n - w_wins)
            wins_raw = int(np.sum(y_f))
            losses_raw = raw_support - wins_raw
            smoothed = (
                (w_wins + policy.prior_strength * base_rate)
                / (w_n + policy.prior_strength)
                if w_n > 0
                else base_rate
            )
            bins.append(
                {
                    "bin": bin_index,
                    "wins": wins_raw,
                    "losses": losses_raw,
                    "support": raw_support,
                    "weighted_support": round(w_n, 6),
                    "raw_win_rate": round(wins_raw / raw_support, 6)
                    if raw_support
                    else None,
                    "smoothed_probability": round(float(smoothed), 6),
                }
            )
        probs = [float(b["smoothed_probability"]) for b in bins]
        pava_weights = [max(1.0, float(b.get("weighted_support") or 0.0)) for b in bins]
        if orientation:
            fitted = _pava_increasing(probs, pava_weights)
        else:
            fitted = list(
                reversed(
                    _pava_increasing(list(reversed(probs)), list(reversed(pava_weights)))
                )
            )
        lo = min(fitted) if fitted else base_rate
        hi = max(fitted) if fitted else base_rate
        for bin_info, prob in zip(bins, fitted):
            bin_info["monotonic_probability"] = round(float(prob), 6)
            points = (
                int(round((prob - lo) / (hi - lo) * max_points))
                if hi - lo > 1e-12
                else 0
            )
            bin_info["points"] = max(0, min(max_points, points))
        for idx in range(1, len(bins)):
            if orientation:
                bins[idx]["points"] = max(bins[idx]["points"], bins[idx - 1]["points"])
            else:
                bins[idx]["points"] = min(bins[idx]["points"], bins[idx - 1]["points"])
        axes.append(
            {
                "axis": str(info.get("axis") or axis_for_feature(feature)),
                "feature": feature,
                "feature_block": feature_block(feature),
                "orientation": "higher_is_better" if orientation else "lower_is_better",
                "higher_is_better": orientation,
                "max_points": max_points,
                "thresholds": edges,
                "bins": bins,
                "missing_points": 0,
                "screening": {
                    k: info.get(k)
                    for k in (
                        "n",
                        "wins",
                        "losses",
                        "auc",
                        "effect_size",
                        "p_value",
                        "q_value",
                        "same_sign_blocks",
                        "considered_blocks",
                        "same_sign_assets",
                        "considered_assets",
                        "asset_same_sign_ratio",
                        "source_consistent",
                    )
                },
            }
        )
    total_max = int(sum(int(axis["max_points"]) for axis in axes))
    # Calibrate total score -> decisive win probability on discovery only.
    total_scores = np.zeros(len(dec), dtype=np.int32)
    for axis in axes:
        feature = axis["feature"]
        values = dec[feature].to_numpy(dtype=np.float64, copy=False)
        finite = np.isfinite(values)
        pts = np.array([int(b["points"]) for b in axis["bins"]], dtype=np.int32)
        thresholds = np.array(axis["thresholds"], dtype=np.float64)
        idx = (
            np.searchsorted(thresholds, values[finite], side="right")
            if thresholds.size
            else np.zeros(int(finite.sum()), dtype=np.int64)
        )
        idx = np.clip(idx, 0, pts.size - 1)
        add = np.zeros(len(dec), dtype=np.int32)
        add[finite] = pts[idx]
        total_scores += add
    total_scores = np.clip(total_scores, 0, max(1, total_max))
    win_flags = (dec["outcome"] == "win").to_numpy(dtype=np.float64)
    raw_prob: List[float] = []
    pava_weights_total: List[float] = []
    for total in range(total_max + 1):
        mask = total_scores == total
        w_f = weights[mask]
        w_n = float(np.sum(w_f))
        w_wins = float(np.sum(w_f * win_flags[mask]))
        smoothed = (
            (w_wins + policy.prior_strength * base_rate)
            / (w_n + policy.prior_strength)
            if w_n > 0
            else base_rate
        )
        raw_prob.append(float(smoothed))
        pava_weights_total.append(max(1.0, w_n))
    calibrated = _pava_increasing(raw_prob, pava_weights_total)
    calibrated = [max(0.02, min(0.98, float(v))) for v in calibrated]
    total_to_probability = {
        str(total): round(calibrated[total], 6) for total in range(total_max + 1)
    }
    scorecard: Dict[str, Any] = {
        "schema_version": SCORECARD_V3_SCHEMA_VERSION,
        "scorecard_id": f"{bundle_id}-scorecard",
        "signal_generation": SIGNAL_GENERATION,
        "feature_schema_version": V6_FEATURE_SCHEMA_VERSION,
        "axes": axes,
        "total_max_points": total_max,
        "missing_value_policy": "zero_axis_points",
        "calibration": {
            "method": "asset_weighted_beta_shrunk_pava_total_score",
            "fit_split": "discovery",
            "base_win_rate": round(base_rate, 6),
            "prior_strength": float(policy.prior_strength),
            "total_to_probability": total_to_probability,
            "probability_clip": [0.02, 0.98],
            "note": "Probability is decisive-win probability; EV applies payout and draw neutrality.",
        },
    }
    return scorecard


# ---------------------------------------------------------------------------
# Playbook rules and family metrics
# ---------------------------------------------------------------------------


def _family_metrics_df(
    discovery: Any,
    validation: Any,
    *,
    policy: SimulationPolicy,
) -> List[Dict[str, Any]]:
    families = sorted(
        set(discovery["family_id"].dropna().astype(str).tolist())
        | set(validation["family_id"].dropna().astype(str).tolist())
    )
    output: List[Dict[str, Any]] = []
    for family in families:
        disc = discovery[discovery["family_id"] == family]
        val = validation[validation["family_id"] == family]
        disc_dec = disc[disc["outcome"].isin(["win", "loss"])]
        val_dec = val[val["outcome"].isin(["win", "loss"])]
        disc_ev = _simple_mean(disc_dec)
        val_summary = outcome_summary(
            val_dec,
            policy=policy,
            seed_text=f"family:{family}",
            n_boot=min(policy.bootstrap_reps, 100),
        )
        val_ev = val_summary.get("ev_mean")
        val_lower = val_summary.get("ev_lower")
        val_events = int(val_summary.get("events") or 0)
        if val_events >= policy.min_validation_events_per_asset and val_lower is not None and float(val_lower) > 0 and (disc_ev or 0) > 0:
            status = "production"
        elif val_events >= policy.min_validation_events_per_asset and (val_ev or 0) <= 0:
            status = "excluded"
        else:
            status = "watch"
        output.append(
            {
                "family_id": family,
                "discovery": {
                    "arms": int(len(disc_dec)),
                    "events": int(disc_dec["event_group_id"].nunique()),
                    "ev_mean": disc_ev,
                },
                "validation": val_summary,
                "status": status,
            }
        )
    return output


def _mine_rules_df(
    discovery: Any,
    validation: Any,
    screening: Sequence[Mapping[str, Any]],
    *,
    policy: SimulationPolicy,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    top = [item["feature"] for item in screening if item.get("stable")][
        : max(12, policy.max_rules_per_side * 4)
    ]
    dec = discovery[discovery["outcome"].isin(["win", "loss"])]
    val_dec = validation[validation["outcome"].isin(["win", "loss"])]
    if len(dec) == 0 or not top:
        return [], []
    candidates: List[Dict[str, Any]] = []
    for feature in top:
        if feature not in dec.columns:
            continue
        vals = dec[feature].to_numpy(dtype=np.float64, copy=False)
        finite = np.isfinite(vals)
        if int(finite.sum()) < policy.rule_min_support:
            continue
        sorted_vals = np.sort(vals[finite])
        for quantile in (0.2, 0.8):
            threshold = float(sorted_vals[int(quantile * (len(sorted_vals) - 1))])
            for op in (">=", "<="):
                mask = finite & (vals >= threshold if op == ">=" else vals <= threshold)
                n = int(mask.sum())
                if n < policy.rule_min_support:
                    continue
                events = int(dec.loc[mask, "event_group_id"].nunique())
                if events < policy.rule_min_events:
                    continue
                ev = _simple_mean(dec.loc[mask])
                if ev is None:
                    continue
                val_vals = val_dec[feature].to_numpy(dtype=np.float64, copy=False)
                val_finite = np.isfinite(val_vals)
                val_mask = val_finite & (
                    val_vals >= threshold if op == ">=" else val_vals <= threshold
                )
                val_events = int(val_dec.loc[val_mask, "event_group_id"].nunique())
                val_ev = _simple_mean(val_dec.loc[val_mask])
                candidates.append(
                    {
                        "feature": feature,
                        "op": op,
                        "threshold": round(threshold, 10),
                        "discovery": {
                            "arms": n,
                            "events": events,
                            "ev_mean": ev,
                        },
                        "validation": {
                            "arms": int(val_mask.sum()),
                            "events": val_events,
                            "ev_mean": val_ev,
                        },
                    }
                )
    candidates.sort(
        key=lambda item: float((item.get("discovery") or {}).get("ev_mean") or -1e9),
        reverse=True,
    )
    positives = candidates[: policy.max_rules_per_side]
    negatives = sorted(
        candidates,
        key=lambda item: float((item.get("discovery") or {}).get("ev_mean") or 0.0),
    )[: policy.max_rules_per_side]
    seen: set = set()
    setup_rules: List[Dict[str, Any]] = []
    veto_rules: List[Dict[str, Any]] = []
    for index, rule in enumerate(positives):
        key = (rule["feature"], rule["op"], rule["threshold"])
        if key in seen:
            continue
        seen.add(key)
        disc_ev = float((rule.get("discovery") or {}).get("ev_mean") or 0.0)
        val = rule.get("validation") or {}
        val_ev = val.get("ev_mean")
        if disc_ev <= 0:
            continue
        status = (
            "production"
            if val.get("events", 0) >= policy.rule_min_validation_events
            and val_ev is not None
            and float(val_ev) > 0
            else "watch"
            if val.get("events", 0) < policy.rule_min_validation_events
            else "excluded"
        )
        setup_rules.append(
            {
                "rule_id": f"v3-stub-setup-{len(setup_rules)+1}",
                "kind": "setup",
                "condition": {
                    "feature": rule["feature"],
                    "op": rule["op"],
                    "threshold": rule["threshold"],
                },
                "discovery": rule["discovery"],
                "validation": rule["validation"],
                "status": status,
            }
        )
    for index, rule in enumerate(negatives):
        key = (rule["feature"], rule["op"], rule["threshold"])
        if key in seen:
            continue
        seen.add(key)
        disc_ev = float((rule.get("discovery") or {}).get("ev_mean") or 0.0)
        if disc_ev >= 0:
            continue
        val = rule.get("validation") or {}
        val_ev = val.get("ev_mean")
        status = (
            "excluded"
            if val.get("events", 0) < policy.rule_min_validation_events
            or val_ev is None
            or float(val_ev) <= 0
            else "watch"
        )
        veto_rules.append(
            {
                "rule_id": f"v3-stub-veto-{len(veto_rules)+1}",
                "kind": "veto",
                "condition": {
                    "feature": rule["feature"],
                    "op": rule["op"],
                    "threshold": rule["threshold"],
                },
                "discovery": rule["discovery"],
                "validation": rule["validation"],
                "status": status,
            }
        )
    return setup_rules, veto_rules


# ---------------------------------------------------------------------------
# View filters and reports
# ---------------------------------------------------------------------------


def active_mask(df: Any) -> Any:
    return df["active_catalog"].astype(bool) & (~df["auxiliary"].astype(bool))


def auxiliary_mask(df: Any) -> Any:
    return df["auxiliary"].astype(bool)


def live_mask(df: Any) -> Any:
    return df["provenance"] == LIVE_PROVENANCE


def synthetic_mask(df: Any) -> Any:
    return df["provenance"] == SYNTHETIC_PROVENANCE


def view_filters(scored: Any) -> Dict[str, Any]:
    active = active_mask(scored)
    aux = auxiliary_mask(scored)
    live = live_mask(scored)
    synthetic = synthetic_mask(scored)
    return {
        "live_primary_dec18_active": active
        & live
        & (scored["session_day"] == "2026-12-18"),
        "live_dec17_active": active
        & live
        & (scored["session_day"] == "2026-12-17"),
        "live_extra_active": active
        & live
        & (~scored["session_day"].isin(["2026-12-17", "2026-12-18"])),
        "live_all_active": active & live,
        "synthetic_all_active": active & synthetic,
        "auxiliary_live": aux & live,
        "auxiliary_synthetic": aux & synthetic,
    }


def build_stub_variant_bundle(
    replay_df: Any,
    *,
    variant: str,
    bundle_dir: Path | str,
    report_dir: Path | str,
    policy: SimulationPolicy,
    source_dataset: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Build, freeze and evaluate one asset-neutral candidate variant."""

    import pandas as pd

    variant_key = str(variant).upper()
    if variant_key not in ("A", "B"):
        raise ValueError("variant must be 'A' or 'B'")
    active = active_mask(replay_df)
    aux = auxiliary_mask(replay_df)
    live = live_mask(replay_df)
    synthetic = synthetic_mask(replay_df)
    if variant_key == "A":
        discovery_mask = synthetic & (active | aux)
        # Primary gate is live Dec 18; Dec 17/extras are reported separately.
        validation_mask = (
            live & active & (replay_df["session_day"] == "2026-12-18")
        )
        validation_all_mask = live & active
        require_source = False
        bundle_id = "iq-event-playbook-v3-stub-synthetic"
    else:
        discovery_mask = (
            synthetic & (active | aux)
        ) | (live & active & (replay_df["session_day"] < "2026-12-18")) | (
            live & aux & (replay_df["session_day"] < "2026-12-18")
        )
        validation_mask = (
            live & active & (replay_df["session_day"] == "2026-12-18")
        )
        validation_all_mask = validation_mask
        require_source = True
        bundle_id = "iq-event-playbook-v3-stub-allpre"
    discovery = replay_df.loc[discovery_mask].copy()
    validation_primary = replay_df.loc[validation_mask].copy()
    validation_all = replay_df.loc[validation_all_mask].copy()
    feature_names = feature_columns(replay_df)
    discovery["_weight"] = _asset_balanced_weights(discovery)
    screening = screen_features_df(
        discovery,
        feature_names=feature_names,
        policy=policy,
        require_source_consistency=require_source,
    )
    selected_axes = select_axes_from_screening(
        screening, min_abs_effect=policy.min_abs_effect
    )
    scorecard = fit_scorecard_df(
        discovery,
        selected_axes,
        policy=policy,
        bundle_id=bundle_id,
    )
    family_rows = _family_metrics_df(
        discovery,
        validation_primary,
        policy=policy,
    )
    setup_rules, veto_rules = _mine_rules_df(
        discovery, validation_primary, screening, policy=policy
    )
    dataset_meta = dict(source_dataset or {})
    dataset_meta.setdefault("variant", variant_key)
    dataset_meta.setdefault("discovery_rows", int(len(discovery)))
    dataset_meta.setdefault(
        "validation_primary_rows", int(len(validation_primary))
    )
    dataset_meta.setdefault("feature_schema_version", V6_FEATURE_SCHEMA_VERSION)
    dataset_meta.setdefault("label_contract_version", LABEL_CONTRACT_VERSION)
    playbook: Dict[str, Any] = {
        "schema_version": PLAYBOOK_V3_SCHEMA_VERSION,
        "playbook_id": bundle_id,
        "signal_generation": SIGNAL_GENERATION,
        "feature_schema_version": V6_FEATURE_SCHEMA_VERSION,
        "label_contract_version": LABEL_CONTRACT_VERSION,
        "created_at": _now_iso(),
        "families": family_rows,
        "setup_rules": setup_rules,
        "veto_rules": veto_rules,
        "source_dataset": dataset_meta,
        "evidence_status": "pending",
        "production_ready": False,
        "notes": [
            "Derived from the 60-second asset-neutral stub tick replay.",
            "Synthetic ticks are discovery data; live Dec 18 is the untouched gate day.",
            "Features are causal v6 features; provenance and asset identity are not inputs.",
        ],
    }
    bands = {
        "schema_version": BANDS_V3_SCHEMA_VERSION,
        "bands_id": "iq-ev-bands-v3",
        "note": "EV bands use EV per unit stake; admission requires positive EV.",
        "reference_payout": 0.86,
        "bands": [dict(item) for item in DEFAULT_EV_BANDS_V3],
    }
    # Evaluate the in-memory bundle on the primary validation view.
    temporary_bundle = {
        "manifest": {
            "bundle_id": bundle_id,
            "schema_version": PLAYBOOK_V3_SCHEMA_VERSION,
            "evidence_status": "pending",
            "production_ready": False,
        },
        "playbook": playbook,
        "scorecard": scorecard,
        "bands": bands,
    }
    # Evaluate all validation rows once, then take the primary gate slice.
    validation_scored_all = score_frame_with_bundle(validation_all, temporary_bundle)
    validation_scored = (
        validation_scored_all
        if variant_key == "B"
        else validation_scored_all.loc[
            validation_scored_all["session_day"] == "2026-12-18"
        ]
    )
    validation_eval = evaluate_split(
        validation_scored,
        label="live_primary_dec18_active",
        policy=policy,
        seed_prefix=f"variant_{variant_key}",
        per_asset=True,
    )
    validation_other_views: Dict[str, Any] = {}
    if variant_key == "A":
        other_masks = {
            "live_dec17_active": validation_scored_all["session_day"] == "2026-12-17",
            "live_extra_active": ~validation_scored_all["session_day"].isin(
                ["2026-12-17", "2026-12-18"]
            ),
            "live_all_active": validation_scored_all["session_day"].notna(),
        }
        for name, mask in other_masks.items():
            validation_other_views[name] = evaluate_split(
                validation_scored_all.loc[mask],
                label=name,
                policy=policy,
                seed_prefix=f"variant_{variant_key}",
                per_asset=False,
                n_boot=min(policy.bootstrap_reps, 100),
            )
    discovery_scored = score_frame_with_bundle(discovery, temporary_bundle)
    discovery_eval = evaluate_split(
        discovery_scored,
        label="discovery_in_sample",
        policy=policy,
        seed_prefix=f"variant_{variant_key}_discovery",
        per_asset=True,
        n_boot=min(policy.bootstrap_reps, 100),
    )
    val_sel = validation_eval.get("selected_per_event") or {}
    val_base = validation_eval.get("base_arms") or {}
    macro = (validation_eval.get("macro") or {}).get("sufficient") or {}
    gates = {
        "discovery_present": bool(len(discovery) > 0),
        "validation_present": bool(len(validation_primary) > 0),
        "validation_events_gate": int(validation_eval.get("complete_events") or 0)
        >= policy.min_validation_events,
        "selected_validation_events_gate": int(val_sel.get("events") or 0)
        >= policy.min_selected_validation_events,
        "validation_selected_ev_positive": bool(
            val_sel.get("ev_mean") is not None and float(val_sel["ev_mean"]) > 0
        ),
        "validation_selected_ev_lower_positive": bool(
            val_sel.get("ev_lower") is not None and float(val_sel["ev_lower"]) > 0
        ),
        "validation_auc_gate": bool(
            val_base.get("auc") is not None and float(val_base["auc"]) >= policy.auc_gate
        ),
        "sufficient_assets_gate": int(macro.get("assets") or 0)
        >= policy.min_sufficient_assets,
        "positive_assets_gate": int(macro.get("assets_positive_ev") or 0)
        >= policy.min_positive_assets,
    }
    production_ready = all(bool(v) for v in gates.values())
    if len(validation_primary) == 0:
        evidence_status = "discovery_only"
    elif int(validation_eval.get("complete_events") or 0) < policy.min_validation_events:
        evidence_status = "insufficient_validation"
    elif production_ready:
        evidence_status = "holdout_positive"
    else:
        evidence_status = "validation_failed"
    playbook["evidence_status"] = evidence_status
    playbook["production_ready"] = production_ready
    playbook["gates"] = gates
    scorecard["source_dataset"] = dataset_meta
    scorecard["evidence_status"] = evidence_status
    scorecard["evaluation"] = {
        "discovery": discovery_eval,
        "validation": validation_eval,
    }
    bundle_path = Path(bundle_dir)
    bundle_path.mkdir(parents=True, exist_ok=True)
    _write_json(bundle_path / "playbook.json", _jsonable(playbook))
    _write_json(bundle_path / "scorecard.json", _jsonable(scorecard))
    _write_json(bundle_path / "bands.json", _jsonable(bands))
    # Worked example from first primary validation arm, using scorecard scoring.
    if len(validation_primary) > 0:
        row = validation_primary.iloc[0]
        features_row = {
            str(axis["feature"]): (
                float(row[axis["feature"]])
                if axis["feature"] in validation_primary.columns
                and pd.notna(row[axis["feature"]])
                else None
            )
            for axis in scorecard.get("axes") or []
        }
        worked = {
            "schema_version": 1,
            "note": "Worked example uses causal replay features; no outcome is used by scoring.",
            "example_split": "validation_primary",
            "asset": str(row.get("asset")),
            "event_group_id": str(row.get("event_group_id")),
            "arm": {
                "candidate_id": str(row.get("candidate_id")),
                "direction": str(row.get("direction")),
                "trigger_level": str(row.get("trigger_level")),
                "family_id": str(row.get("family_id")),
                "payout_rate": float(row.get("payout_rate") or 0.86),
                "outcome": row.get("outcome"),
            },
            "axis_features": features_row,
            "score": {
                "score": int(validation_scored.iloc[0]["score"]),
                "max_score": int(scorecard.get("total_max_points") or 0),
                "probability": float(validation_scored.iloc[0]["probability"]),
                "expected_value": float(validation_scored.iloc[0]["expected_value"]),
                "band": str(validation_scored.iloc[0]["band"]),
                "admission": str(validation_scored.iloc[0]["admission"]),
            },
        }
    else:
        worked = {"schema_version": 1, "note": "no validation rows", "score": {}}
    _write_json(bundle_path / "examples" / "worked_example.json", _jsonable(worked))
    files = {
        "playbook.json": _sha256(bundle_path / "playbook.json"),
        "scorecard.json": _sha256(bundle_path / "scorecard.json"),
        "bands.json": _sha256(bundle_path / "bands.json"),
        "examples/worked_example.json": _sha256(
            bundle_path / "examples" / "worked_example.json"
        ),
    }
    manifest: Dict[str, Any] = {
        "schema_version": PLAYBOOK_V3_SCHEMA_VERSION,
        "bundle_id": bundle_id,
        "signal_generation": SIGNAL_GENERATION,
        "feature_schema_version": V6_FEATURE_SCHEMA_VERSION,
        "label_contract_version": LABEL_CONTRACT_VERSION,
        "created_at": _now_iso(),
        "tool_version": "v6-stub-simulation-1",
        "variant": variant_key,
        "files": files,
        "source_dataset": dataset_meta,
        "split": {
            "discovery": "synthetic-only"
            if variant_key == "A"
            else "synthetic plus live pre-2026-12-18",
            "validation_primary": "live 2026-12-18 active catalog",
        },
        "counts": {
            "discovery_events": int(discovery["event_group_id"].nunique()),
            "discovery_arms": int(len(discovery)),
            "validation_events": int(validation_primary["event_group_id"].nunique()),
            "validation_arms": int(len(validation_primary)),
            "features_screened": len(screening),
            "stable_features": sum(1 for item in screening if item.get("stable")),
            "axes": len(scorecard.get("axes") or []),
            "families": len(family_rows),
            "setup_rules": len(setup_rules),
            "veto_rules": len(veto_rules),
        },
        "gates": gates,
        "evidence_status": evidence_status,
        "production_ready": production_ready,
        "promotion": {
            "status": "approved" if production_ready else "rejected",
            "note": "Offline simulation candidate only; no runtime cutover or automatic activation.",
        },
        "validation": {
            "primary": validation_eval,
            "other_live_views": validation_other_views,
            "discovery_in_sample": discovery_eval,
        },
        "screening_top": screening[:25],
    }
    _write_json(bundle_path / "manifest.json", _jsonable(manifest))
    report_payload = {
        "schema_version": 1,
        "generated_at": _now_iso(),
        "variant": variant_key,
        "bundle_id": bundle_id,
        "bundle_dir": str(bundle_path),
        "policy": policy.to_dict(),
        "manifest": manifest,
        "screening": screening,
        "selected_axes": selected_axes,
        "discovery_evaluation": discovery_eval,
        "validation_evaluation": validation_eval,
        "validation_other_live_views": validation_other_views,
        "families": family_rows,
        "setup_rules": setup_rules,
        "veto_rules": veto_rules,
    }
    rp = Path(report_dir)
    rp.mkdir(parents=True, exist_ok=True)
    _write_json(rp / f"variant_{variant_key}_report.json", _jsonable(report_payload))
    _write_variant_markdown(
        rp / f"variant_{variant_key}_report.md",
        variant_key,
        manifest,
        validation_eval,
        discovery_eval,
        selected_axes,
    )
    return {
        "variant": variant_key,
        "bundle_dir": str(bundle_path),
        "manifest": manifest,
        "evidence_status": evidence_status,
        "production_ready": production_ready,
        "gates": gates,
        "selected_axes": selected_axes,
        "validation": validation_eval,
    }


def _write_variant_markdown(
    path: Path,
    variant: str,
    manifest: Mapping[str, Any],
    validation: Mapping[str, Any],
    discovery: Mapping[str, Any],
    selected_axes: Sequence[Mapping[str, Any]],
) -> None:
    lines = [
        f"# V6 Stub Simulation — Variant {variant}",
        "",
        f"- Bundle: `{manifest.get('bundle_id')}` at `{manifest.get('files')}`",
        f"- Discovery: {manifest.get('split', {}).get('discovery')}",
        f"- Validation: {manifest.get('split', {}).get('validation_primary')}",
        f"- Evidence status: `{manifest.get('evidence_status')}`",
        f"- Production ready: `{manifest.get('production_ready')}`",
        f"- Counts: `{json.dumps(manifest.get('counts'), sort_keys=True)}`",
        "",
        "## Gates",
        "",
    ]
    for key, value in (manifest.get("gates") or {}).items():
        lines.append(f"- `{key}`: {value}")
    lines.extend(
        [
            "",
            "## Selected axes",
            "",
        ]
    )
    for item in selected_axes:
        lines.append(
            f"- **{item.get('axis')}**: `{item.get('feature')}` "
            f"(AUC={item.get('auc')}, effect={item.get('effect_size')}, "
            f"q={item.get('q_value')}, max_points={item.get('max_points')}, "
            f"assets={item.get('same_sign_assets')}/{item.get('considered_assets')}, "
            f"blocks={item.get('same_sign_blocks')}/{item.get('considered_blocks')})"
        )
    val_macro = validation.get("macro", {})
    sel = validation.get("selected_per_event", {})
    base = validation.get("base_arms", {})
    lines.extend(
        [
            "",
            "## Primary validation (live Dec 18 active 17)",
            "",
            f"- Events total / complete: {validation.get('events_total')} / {validation.get('complete_events')}",
            f"- Selected events: {sel.get('events')} (selection rate {validation.get('selection_rate')})",
            f"- Base AUC: {base.get('auc')} | Brier: {base.get('brier')}",
            f"- Base EV: {base.get('ev_mean')} CI [{base.get('ev_lower')}, {base.get('ev_upper')}]",
            f"- Selected EV: {sel.get('ev_mean')} CI [{sel.get('ev_lower')}, {sel.get('ev_upper')}]",
            f"- Macro sufficient: {json.dumps(val_macro.get('sufficient'), sort_keys=True)}",
            f"- Insufficient assets: {val_macro.get('insufficient_assets')}",
            "",
            "## Discovery in-sample",
            "",
            f"- Base EV: {discovery.get('base_arms', {}).get('ev_mean')}, AUC: {discovery.get('base_arms', {}).get('auc')}",
            f"- Selected EV: {discovery.get('selected_per_event', {}).get('ev_mean')} on {discovery.get('selected_per_event', {}).get('events')} events",
            "",
        ]
    )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# Replay benchmark (frozen v3)
# ---------------------------------------------------------------------------


def evaluate_frozen_v3(
    replay_df: Any,
    *,
    bundle: Mapping[str, Any],
    policy: SimulationPolicy,
    report_dir: Path | str,
    benchmark_assets_by_view: Optional[Mapping[str, Sequence[str]]] = None,
) -> Dict[str, Any]:
    scored = score_frame_with_bundle(replay_df, bundle)
    filters = view_filters(scored)
    views: Dict[str, Any] = {}
    for name, mask in filters.items():
        subset = scored.loc[mask]
        if name == "synthetic_all_active":
            per_asset = True
            n_boot = min(policy.bootstrap_reps, 120)
        elif name == "auxiliary_live":
            per_asset = True
            n_boot = 80
        elif name == "auxiliary_synthetic":
            per_asset = True
            n_boot = 80
        else:
            per_asset = True
            n_boot = policy.bootstrap_reps
        views[name] = evaluate_split(
            subset,
            label=name,
            policy=policy,
            seed_prefix="frozen_v3",
            per_asset=per_asset,
            n_boot=n_boot,
        )
    # Per-asset provenance/day table for active assets.
    active_scored = scored.loc[active_mask(scored)]
    provenance_day: Dict[str, Any] = {}
    if len(active_scored):
        for (provenance, day), group in active_scored.groupby(
            ["provenance", "session_day"], sort=True
        ):
            key = f"{provenance}|{day}"
            provenance_day[key] = {
                "rows": int(len(group)),
                "events": int(group["event_group_id"].nunique()),
                "active_assets": int(group["asset"].nunique()),
                "complete_events": int(
                    group.loc[group["complete_event"], "event_group_id"].nunique()
                ),
                "selected_ev_mean": _simple_mean(_select_best(group[group["complete_event"]])),
            }
    payload = {
        "schema_version": 1,
        "generated_at": _now_iso(),
        "bundle_id": (bundle.get("manifest") or {}).get("bundle_id"),
        "evidence_status": (bundle.get("manifest") or {}).get("evidence_status"),
        "production_ready": bool((bundle.get("manifest") or {}).get("production_ready")),
        "views": views,
        "provenance_day_active": provenance_day,
    }
    rp = Path(report_dir)
    rp.mkdir(parents=True, exist_ok=True)
    _write_json(rp / "frozen_v3_replay_report.json", _jsonable(payload))
    lines = [
        "# Frozen V3 Playbook/Scorecard — All-Source Stub Replay Benchmark",
        "",
        f"- Bundle: `{payload['bundle_id']}`",
        f"- Manifest evidence: `{payload['evidence_status']}` / production_ready={payload['production_ready']}",
        "",
        "## Views",
        "",
    ]
    for name, view in views.items():
        if not view or not view.get("events_total"):
            lines.append(f"- **{name}**: no rows")
            continue
        sel = view.get("selected_per_event") or {}
        base = view.get("base_arms") or {}
        macro = (view.get("macro") or {}).get("sufficient") or {}
        lines.append(
            f"- **{name}**: events={view.get('complete_events')}/{view.get('events_total')}, "
            f"AUC={base.get('auc')}, baseEV={base.get('ev_mean')}, "
            f"selected={sel.get('events')} EV={sel.get('ev_mean')} "
            f"CI=[{sel.get('ev_lower')}, {sel.get('ev_upper')}], "
            f"macro sufficient assets={macro.get('assets')} AUC={macro.get('macro_auc')} "
            f"EV={macro.get('macro_selected_ev_mean')} positive_assets={macro.get('assets_positive_ev')}"
        )
    lines.extend(["", "## Active provenance/day coverage", ""])
    for key, value in provenance_day.items():
        lines.append(f"- `{key}`: {json.dumps(value, sort_keys=True)}")
    (rp / "frozen_v3_replay_report.md").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )
    return payload


__all__ = [
    "DEFAULT_EV_BANDS_V3",
    "META_COLUMNS",
    "SCORE_META_COLUMNS",
    "SIMULATION_SCHEMA_VERSION",
    "SimulationPolicy",
    "active_mask",
    "auxiliary_mask",
    "band_metrics",
    "build_stub_variant_bundle",
    "calibration_bins",
    "evaluate_frozen_v3",
    "evaluate_split",
    "feature_columns",
    "fit_scorecard_df",
    "live_mask",
    "outcome_summary",
    "score_frame_with_bundle",
    "screen_features_df",
    "select_axes_from_screening",
    "synthetic_mask",
    "view_filters",
]
