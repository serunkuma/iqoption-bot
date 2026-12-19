"""Dataset, training, and evaluation for native v6 trained packages."""

from __future__ import annotations

import csv
import hashlib
import json
import math
import statistics
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from engines.signal.event_driven.playbook_v4 import (
    DEFAULT_DISCOVERY_END_DAY,
    DEFAULT_SYNTH_VALIDATION_DAYS,
    BlitzPolicy,
    PRICE_FEATURE_NAMES,
    PRICE_FEATURE_SCHEMA_VERSION,
    classify_ev_band,
    expected_value,
    feature_row,
    load_asset_replay_data,
    load_bundle,
    score_v4_features,
    simulate_family_trades,
    verify_bundle,
)

from .adapters.playbook_v4 import PlaybookV4Adapter
from .contracts import (
    SIGNAL_V6_ENGINE,
    TRAINED_FEATURE_SCHEMA_VERSION,
    TRAINED_PACKAGE_FORMAT,
    TRAINED_PACKAGE_SCHEMA_VERSION,
)
from .features import feature_dict_for_candidate, feature_names_for_families
from .package import (
    SignalV6TrainedPackage,
    load_v6_trained_package,
)

V6_TRAINED_DATASET_SCHEMA_VERSION = "signal_v6_trained_dataset.1.0.0"
V6_TRAINED_TOOL_VERSION = "signal-v6-trained-1"


def _finite(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _session_split(
    provenance: str,
    day: str,
    *,
    discovery_end_day: str,
    synth_validation_days: Sequence[str],
    live_days: Optional[Sequence[str]],
) -> str:
    if provenance == "synthetic_5s":
        if day <= str(discovery_end_day):
            return "discovery"
        if day in set(synth_validation_days):
            return "validation_synth"
        return "other_synthetic"
    if provenance == "live":
        if live_days is None or day in set(live_days):
            return "validation_live"
        return "other_live"
    return "other"


def _resolve_payout(asset: str, payout_rate: Optional[float]) -> float:
    if payout_rate is not None:
        return float(payout_rate)
    try:
        from engines.signal.event_driven.v6_event_dataset import load_payout_rates

        rates = load_payout_rates(
            Path("data/payouts"), Path("data/models"), default=0.86
        )
        return float(rates.get(asset, 0.86))
    except Exception:
        return 0.86


def build_v6_training_dataset(
    *,
    asset: str,
    bundle_dir: Path | str,
    settings_path: Path | str = "settings.json",
    tick_root: Path | str = "data/ticks",
    history_root: Path | str = "data/history/assets",
    schedules: Optional[Mapping[str, Any]] = None,
    payout_rate: Optional[float] = None,
    output_path: Optional[Path | str] = None,
    discovery_end_day: str = DEFAULT_DISCOVERY_END_DAY,
    synth_validation_days: Sequence[str] = DEFAULT_SYNTH_VALIDATION_DAYS,
    live_days: Optional[Sequence[str]] = None,
    policy: BlitzPolicy = BlitzPolicy(),
) -> Dict[str, Any]:
    """Build the v6 trained candidate dataset for one asset from v4 families."""

    adapter = PlaybookV4Adapter(
        bundle_dir,
        asset,
        allow_watch_families=True,
        require_production_evidence=False,
    )
    bundle = adapter.bundle
    family_ids = list(adapter.family_ids)
    feature_names = feature_names_for_families(family_ids)
    schedule = (schedules or {}).get(asset)
    settings_path = Path(settings_path)
    if not settings_path.is_absolute():
        settings_path = Path(".") / settings_path
    try:
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        settings = {}
    lane = None
    for item in settings.get("lanes") or []:
        if isinstance(item, Mapping) and str(item.get("symbol")) == asset:
            lane = dict(item)
            break
    if lane is not None and isinstance(lane.get("schedule"), Mapping) and schedule is None:
        raise ValueError(
            f"asset {asset!r} has a schedule; pass schedules={{asset: TradingSchedule}} "
            "from the tools/caller layer"
        )
    payout = _resolve_payout(asset, payout_rate)
    data = load_asset_replay_data(
        asset,
        tick_root=tick_root,
        history_root=history_root,
        bar_seconds=policy.bar_seconds,
    )
    rows: List[Dict[str, Any]] = []
    counters: Dict[str, int] = {}
    for provenance, series, ticks in (
        ("synthetic_5s", data.synthetic, data.synthetic_ticks),
        ("live", data.live, data.live_ticks),
    ):
        counters[provenance] = {"bars": len(series), "families": 0, "rows": 0}
        for family in adapter.families:
            family_id = str(family.get("family_id") or "")
            counters[provenance]["families"] += 1
            result = simulate_family_trades(
                series,
                ticks[0],
                ticks[1],
                family,
                bundle=None,
                schedule=schedule,
                payout_rate=payout,
                policy=policy,
                include_features=True,
                apply_admission=False,
            )
            for trade in result.get("trades") or []:
                day = str(trade.get("session_day") or "")
                split = _session_split(
                    provenance,
                    day,
                    discovery_end_day=discovery_end_day,
                    synth_validation_days=synth_validation_days,
                    live_days=live_days,
                )
                if split == "other":
                    continue
                features = dict(trade.get("features") or {})
                scoring = score_v4_features(
                    bundle.get("scorecard") or {}, features, family_id=family_id
                )
                p_playbook = _finite(scoring.get("probability"))
                ev_playbook = (
                    expected_value(p_playbook, payout)
                    if p_playbook is not None
                    else None
                )
                playbook_eval = {
                    "score": scoring.get("score"),
                    "max_score": scoring.get("max_score"),
                    "axes": scoring.get("axes") or [],
                    "probability": p_playbook,
                    "expected_value": round(ev_playbook, 8)
                    if ev_playbook is not None
                    else None,
                }
                feature_map = feature_dict_for_candidate(
                    features, playbook_eval, family_id, family_ids
                )
                outcome = str(trade.get("outcome") or "")
                label_win = 1 if outcome == "win" else 0 if outcome == "loss" else None
                rows.append(
                    {
                        "schema_version": V6_TRAINED_DATASET_SCHEMA_VERSION,
                        "asset": asset,
                        "family_id": family_id,
                        "side": str(family.get("side") or trade.get("side") or ""),
                        "signal_timestamp": float(trade.get("signal_timestamp") or 0.0),
                        "entry_timestamp": trade.get("entry_timestamp"),
                        "expiry_timestamp": trade.get("expiry_timestamp"),
                        "entry_price": trade.get("entry_price"),
                        "exit_price": trade.get("exit_price"),
                        "session_day": day,
                        "provenance": provenance,
                        "split": split,
                        "outcome": outcome,
                        "label_win": label_win,
                        "net_return": trade.get("net_return"),
                        "payout_rate": payout,
                        "feature_value": trade.get("feature_value"),
                        "features": features,
                        "playbook": playbook_eval,
                        "feature_vector": feature_map,
                    }
                )
                counters[provenance]["rows"] += 1
    out_path = (
        Path(output_path)
        if output_path is not None
        else Path("data/event_datasets") / asset / "v6_trained.jsonl"
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n")
    split_counts: Dict[str, int] = {}
    for row in rows:
        split_counts[str(row["split"])] = split_counts.get(str(row["split"]), 0) + 1
    meta = {
        "schema_version": V6_TRAINED_DATASET_SCHEMA_VERSION,
        "tool_version": V6_TRAINED_TOOL_VERSION,
        "asset": asset,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "playbook_bundle": {
            "bundle_id": adapter.bundle_id,
            "schema_version": adapter.bundle_schema_version,
            "files": dict(adapter.manifest_files),
        },
        "payout_rate": payout,
        "feature_schema_version": TRAINED_FEATURE_SCHEMA_VERSION,
        "feature_names": feature_names,
        "family_ids": family_ids,
        "split_counts": split_counts,
        "rows": len(rows),
        "counters": counters,
        "dataset_path": str(out_path),
        "dataset_sha256": hashlib.sha256(out_path.read_bytes()).hexdigest(),
        "split_definitions": {
            "discovery_synthetic_days": f"<= {discovery_end_day}",
            "synth_validation_days": list(synth_validation_days),
            "live_days": list(live_days) if live_days is not None else "all_live",
        },
    }
    meta_path = out_path.with_suffix(".meta.json")
    meta_path.write_text(json.dumps(meta, indent=2, sort_keys=True), encoding="utf-8")
    return meta


def read_v6_training_rows(path: Path | str) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    with Path(path).open("r", encoding="utf-8") as handle:
        for line in handle:
            text = line.strip()
            if not text:
                continue
            row = json.loads(text)
            if isinstance(row, Mapping):
                rows.append(dict(row))
    return rows


def _median(values: Iterable[float]) -> float:
    cleaned = [float(v) for v in values if math.isfinite(float(v))]
    return float(statistics.median(cleaned)) if cleaned else 0.0


def _feature_value(
    row: Mapping[str, Any], name: str, medians: Mapping[str, float]
) -> float:
    vector = row.get("feature_vector")
    raw = vector.get(name) if isinstance(vector, Mapping) else None
    number = _finite(raw)
    if number is None:
        number = float(medians.get(name, 0.0))
    return float(number)


def _row_metrics(
    rows: Sequence[Mapping[str, Any]],
    probabilities: Sequence[float],
    *,
    bundle: Mapping[str, Any],
    payout_rate: float,
    min_probability: float,
) -> Dict[str, Any]:
    bands_doc = bundle.get("bands") or {}
    bands = bands_doc.get("bands") if isinstance(bands_doc, Mapping) else bands_doc
    n = len(rows)
    wins = losses = draws = 0
    probs: List[float] = []
    ys: List[int] = []
    decisive_probs: List[float] = []
    evs: List[float] = []
    selected_evs: List[float] = []
    selected_n = 0
    wins_sel = losses_sel = 0
    days: set[str] = set()
    for row, probability in zip(rows, probabilities):
        if row.get("session_day"):
            days.add(str(row["session_day"]))
        p = float(probability)
        probs.append(p)
        outcome = str(row.get("outcome") or "")
        net = _finite(row.get("net_return"))
        if outcome == "win":
            wins += 1
            ys.append(1)
            decisive_probs.append(p)
        elif outcome == "loss":
            losses += 1
            ys.append(0)
            decisive_probs.append(p)
        elif outcome == "draw":
            draws += 1
        if net is not None:
            evs.append(float(net))
        ev = expected_value(p, payout_rate)
        band = classify_ev_band(ev, bands)
        if p >= float(min_probability) and str(band.get("admission")) == "allow":
            selected_n += 1
            if net is not None:
                selected_evs.append(float(net))
            if outcome == "win":
                wins_sel += 1
            elif outcome == "loss":
                losses_sel += 1
    decisive = wins + losses
    win_rate = wins / decisive if decisive else None
    avg_ev = sum(evs) / len(evs) if evs else None
    selected_ev = sum(selected_evs) / len(selected_evs) if selected_evs else None
    selected_wr = (
        wins_sel / (wins_sel + losses_sel)
        if (wins_sel + losses_sel)
        else None
    )
    brier = (
        sum((p - y) ** 2 for p, y in zip(decisive_probs, ys)) / len(ys)
        if ys
        else None
    )
    auc = None
    if ys and len(set(ys)) >= 2:
        try:
            from sklearn.metrics import roc_auc_score

            auc = float(roc_auc_score(ys, decisive_probs))
        except Exception:
            auc = None
    return {
        "rows": n,
        "decisive": decisive,
        "wins": wins,
        "losses": losses,
        "draws": draws,
        "win_rate": round(win_rate, 6) if win_rate is not None else None,
        "expected_value": round(avg_ev, 6) if avg_ev is not None else None,
        "selected": selected_n,
        "selected_expected_value": round(selected_ev, 6) if selected_ev is not None else None,
        "selected_win_rate": round(selected_wr, 6) if selected_wr is not None else None,
        "brier": round(brier, 6) if brier is not None else None,
        "auc": round(auc, 6) if auc is not None else None,
        "avg_probability": round(sum(probs) / len(probs), 6) if probs else None,
        "days": len(days),
        "day_list": sorted(days),
    }


def _predict_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    feature_names: Sequence[str],
    medians: Mapping[str, float],
    mean: Sequence[float],
    scale: Sequence[float],
    coefficients: Sequence[float],
    intercept: float,
) -> List[float]:
    out: List[float] = []
    for row in rows:
        total = float(intercept)
        for index, name in enumerate(feature_names):
            value = _feature_value(row, name, medians)
            total += ((value - float(mean[index])) / float(scale[index])) * float(
                coefficients[index]
            )
        if total >= 0:
            p = 1.0 / (1.0 + math.exp(-min(total, 60.0)))
        else:
            z = math.exp(max(total, -60.0))
            p = z / (1.0 + z)
        out.append(max(1e-6, min(1.0 - 1e-6, p)))
    return out


def evaluate_v6_package_rows(
    asset: str,
    rows: Sequence[Mapping[str, Any]],
    bundle: Mapping[str, Any],
    package: SignalV6TrainedPackage,
) -> Dict[str, Any]:
    """Evaluate a native v6 package on dataset rows (no fitting)."""

    all_rows = [dict(r) for r in rows if str(r.get("asset") or "") == str(asset)]
    if not all_rows:
        raise ValueError(f"no dataset rows for asset {asset!r}")
    bundle_manifest = bundle.get("manifest") or {}
    package.verify_against_bundle(bundle)
    payout = package.payout_rate or _resolve_payout(asset, None)
    probs = [package.predict(r.get("feature_vector") or {}) for r in all_rows]
    by_split: Dict[str, List[int]] = {}
    for index, row in enumerate(all_rows):
        by_split.setdefault(str(row.get("split") or "other"), []).append(index)
    metrics: Dict[str, Any] = {}
    for split, indices in sorted(by_split.items()):
        sub_rows = [all_rows[i] for i in indices]
        sub_probs = [probs[i] for i in indices]
        metrics[split] = _row_metrics(
            sub_rows,
            sub_probs,
            bundle=bundle,
            payout_rate=payout,
            min_probability=package.min_probability,
        )
    return {
        "asset": asset,
        "package_id": package.package_id,
        "playbook_bundle_id": bundle_manifest.get("bundle_id"),
        "metrics": metrics,
    }


def _decision_gates(
    metrics: Mapping[str, Any],
    bundle: Mapping[str, Any],
    *,
    min_discovery_decisive: int,
    min_synth_decisive: int,
    min_live_decisive: int,
    min_live_days: int,
) -> Tuple[Dict[str, bool], str, bool]:
    discovery = metrics.get("discovery") or {}
    synth = metrics.get("validation_synth") or {}
    live = metrics.get("validation_live") or {}
    manifest = bundle.get("manifest") or {}
    gates = {
        "bundle_production_ready": bool(manifest.get("production_ready")),
        "discovery_support": int(discovery.get("decisive") or 0) >= int(min_discovery_decisive),
        "synth_validation_support": int(synth.get("selected") or 0) >= int(min_synth_decisive),
        "live_validation_support": int(live.get("selected") or 0) >= int(min_live_decisive),
        "live_validation_days": int(live.get("days") or 0) >= int(min_live_days),
        "live_selected_ev_positive": (
            live.get("selected_expected_value") is not None
            and float(live.get("selected_expected_value")) > 0.0
        ),
        "live_auc_gate": (
            live.get("auc") is not None and float(live.get("auc")) >= 0.55
        ),
        "provenance_separation": bool(discovery and synth and live),
    }
    production_ready = all(gates.values())
    if not live and not synth:
        evidence = "discovery_only"
    elif production_ready:
        evidence = "holdout_positive"
    elif (
        int(live.get("selected") or 0) < int(min_live_decisive)
        or int(live.get("days") or 0) < int(min_live_days)
        or not gates["bundle_production_ready"]
    ):
        evidence = "insufficient_validation"
    else:
        evidence = "validation_failed"
    return gates, evidence, production_ready


def train_v6_package(
    *,
    asset: str,
    rows: Sequence[Mapping[str, Any]],
    bundle: Mapping[str, Any],
    bundle_dir: Path | str = "config/playbooks/v4",
    output_path: Optional[Path | str] = None,
    write: bool = False,
    min_probability: float = 0.0,
    payout_rate: Optional[float] = None,
    promotion_scope: str = "paper",
    random_state: int = 42,
    discovery_end_day: str = DEFAULT_DISCOVERY_END_DAY,
    min_discovery_decisive: int = 30,
    min_synth_decisive: int = 20,
    min_live_decisive: int = 100,
    min_live_days: int = 2,
) -> Dict[str, Any]:
    """Fit and optionally write a native v6 trained package on v4 candidates."""

    adapter = PlaybookV4Adapter(
        bundle_dir,
        asset,
        allow_watch_families=True,
        require_production_evidence=False,
    )
    bundle = adapter.bundle
    family_ids = list(adapter.family_ids)
    feature_names = feature_names_for_families(family_ids)
    all_rows = [
        dict(r)
        for r in rows
        if str(r.get("asset") or asset) == str(asset)
    ]
    if not all_rows:
        raise ValueError(f"no training rows for asset {asset!r}")
    discovery_rows = [
        r
        for r in all_rows
        if str(r.get("split") or "") == "discovery"
        and r.get("label_win") in (0, 1)
        and r.get("outcome") in ("win", "loss")
    ]
    if not discovery_rows:
        raise ValueError("no decisive discovery rows available for training")
    payout = _resolve_payout(asset, payout_rate)
    medians = {
        name: _median(
            value
            for value in (
                _finite((r.get("feature_vector") or {}).get(name))
                for r in discovery_rows
            )
            if value is not None
        )
        for name in feature_names
    }
    X = [
        [_feature_value(r, name, medians) for name in feature_names]
        for r in discovery_rows
    ]
    y = [int(r["label_win"]) for r in discovery_rows]
    import numpy as np

    X_arr = np.asarray(X, dtype=float)
    mean = X_arr.mean(axis=0) if len(X_arr) else np.zeros(len(feature_names))
    scale = X_arr.std(axis=0) if len(X_arr) else np.ones(len(feature_names))
    scale = np.where(scale <= 1e-12, 1.0, scale)
    classes = set(y)
    if len(classes) >= 2 and len(X_arr) >= 2:
        from sklearn.linear_model import LogisticRegression

        Xs = (X_arr - mean) / scale
        model = LogisticRegression(
            C=0.5,
            max_iter=2000,
            class_weight="balanced",
            random_state=int(random_state),
            solver="lbfgs",
        )
        model.fit(Xs, y)
        coefficients = [float(v) for v in model.coef_[0]]
        intercept = float(model.intercept_[0])
        model_type = "logistic_regression"
    else:
        coefficients = [0.0 for _ in feature_names]
        p_const = (sum(y) + 1.0) / (len(y) + 2.0) if y else 0.5
        p_const = max(1e-6, min(1.0 - 1e-6, p_const))
        intercept = float(math.log(p_const / (1.0 - p_const)))
        model_type = "logistic_regression"
    # Evaluate on each split using the same coefficients/medians.
    by_split: Dict[str, List[int]] = {}
    for index, row in enumerate(all_rows):
        by_split.setdefault(str(row.get("split") or "other"), []).append(index)
    all_probs = _predict_rows(
        all_rows,
        feature_names=feature_names,
        medians=medians,
        mean=[float(v) for v in mean],
        scale=[float(v) for v in scale],
        coefficients=coefficients,
        intercept=intercept,
    )
    metrics = {}
    for split, indices in sorted(by_split.items()):
        sub_rows = [all_rows[i] for i in indices]
        sub_probs = [all_probs[i] for i in indices]
        metrics[split] = _row_metrics(
            sub_rows,
            sub_probs,
            bundle=bundle,
            payout_rate=payout,
            min_probability=float(min_probability),
        )
    gates, evidence_status, production_ready = _decision_gates(
        metrics,
        bundle,
        min_discovery_decisive=min_discovery_decisive,
        min_synth_decisive=min_synth_decisive,
        min_live_decisive=min_live_decisive,
        min_live_days=min_live_days,
    )
    promotion_scope = str(promotion_scope or "paper").strip().lower()
    if promotion_scope == "live" and not production_ready:
        raise ValueError(
            "cannot write live-scope v6 trained package before production gates pass"
        )
    payload: Dict[str, Any] = {
        "schema_version": TRAINED_PACKAGE_SCHEMA_VERSION,
        "package_format": TRAINED_PACKAGE_FORMAT,
        "engine": SIGNAL_V6_ENGINE,
        "mode": "trained",
        "tool_version": V6_TRAINED_TOOL_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "asset": asset,
        "feature_schema_version": TRAINED_FEATURE_SCHEMA_VERSION,
        "feature_names": feature_names,
        "family_ids": family_ids,
        "medians": medians,
        "model": {
            "type": model_type,
            "mean": [float(v) for v in mean],
            "scale": [float(v) for v in scale],
            "coefficients": coefficients,
            "intercept": intercept,
            "random_state": int(random_state),
        },
        "admission": {
            "min_probability": float(min_probability),
            "payout_rate": payout,
        },
        "playbook_bundle": {
            "bundle_id": adapter.bundle_id,
            "schema_version": adapter.bundle_schema_version,
            "files": dict(adapter.manifest_files),
        },
        "evidence_status": evidence_status,
        "production_ready": bool(production_ready),
        "promotion_scope": promotion_scope,
        "gates": gates,
        "metrics": metrics,
        "training_data": {
            "rows": len(all_rows),
            "discovery_decisive_rows": len(discovery_rows),
            "discovery_end_day": discovery_end_day,
            "split_counts": {
                split: metrics.get(split, {}).get("rows", 0) for split in metrics
            },
        },
    }
    core = {k: v for k, v in payload.items() if k not in ("created_at",)}
    digest = hashlib.sha256(
        json.dumps(core, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]
    payload["package_id"] = f"v6-trained:{asset}:{digest}"
    out_path = (
        Path(output_path)
        if output_path is not None
        else Path("data/models") / asset / "v6_trained.json"
    )
    if write:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        # Validate the written artifact through the runtime loader.
        loaded = load_v6_trained_package(
            out_path, expected_asset=asset, bundle=bundle
        )
        if loaded.package_id != payload["package_id"]:
            raise ValueError("written v6 trained package did not round-trip")
    return {
        "asset": asset,
        "package": payload,
        "package_id": payload["package_id"],
        "output_path": str(out_path),
        "written": bool(write),
        "feature_count": len(feature_names),
        "family_ids": family_ids,
        "evidence_status": evidence_status,
        "production_ready": bool(production_ready),
        "promotion_scope": promotion_scope,
        "gates": gates,
        "metrics": metrics,
    }


__all__ = [
    "V6_TRAINED_DATASET_SCHEMA_VERSION",
    "V6_TRAINED_TOOL_VERSION",
    "build_v6_training_dataset",
    "evaluate_v6_package_rows",
    "read_v6_training_rows",
    "train_v6_package",
]
