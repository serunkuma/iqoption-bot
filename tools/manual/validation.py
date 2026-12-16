"""Read-only holdout/live validation for frozen v2 manual profiles."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any, Dict, Mapping

from tools.manual.offline import PAYOUT
from tools.manual.v2_profiles import (
    ANALYSIS_ROOT,
    DEFAULT_PARQUET,
    MANUAL_CONFIG_ROOT,
    MIN_LIVE_DECIDED_WARNING,
    SEARCH_POLICY_PATH,
    TIER_HOLDOUT_MIN,
    active_hours,
    load_search_policy,
    load_v2_bundle_policy,
    profile_to_calibration,
    prepare_v2_rows,
    simulate_v2,
)

TIERS = ("conservative", "balanced", "aggressive")
SPLITS = ("discovery", "holdout", "live_validation")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _read_split(parquet_path: Path, split: str) -> list[dict[str, Any]]:
    import pandas as pd

    try:
        frame = pd.read_parquet(
            parquet_path, filters=[("split", "==", split)]
        )
    except Exception:
        frame = pd.read_parquet(parquet_path)
        if "split" in frame.columns:
            frame = frame[frame["split"] == split].copy()
    return frame.to_dict("records")


def _compact(split: str, stats: Mapping[str, Any]) -> Dict[str, Any]:
    payload = {
        key: value
        for key, value in stats.items()
        if key not in ("trades_detail", "conditions")
    }
    payload["split"] = split
    return payload


def validate_profiles(
    parquet_path: Path = DEFAULT_PARQUET,
    *,
    asset: str = "XAUUSD_op",
    payout: float = PAYOUT,
    write: bool = True,
) -> Dict[str, Any]:
    """Evaluate frozen profiles on holdout/live once (report-only, no tuning)."""
    parquet_path = Path(parquet_path)
    policy = load_search_policy(SEARCH_POLICY_PATH)
    bundle, matcher_policy = load_v2_bundle_policy()
    profiles: Dict[str, Any] = {}
    payloads: Dict[str, Dict[str, Any]] = {}
    profile_paths: Dict[str, Path] = {}
    for tier in TIERS:
        path = MANUAL_CONFIG_ROOT / asset / f"{tier}.json"
        if not path.is_file():
            continue
        payload = json.loads(path.read_text(encoding="utf-8"))
        calibration = profile_to_calibration(payload)
        profiles[tier] = calibration
        payloads[tier] = payload
        profile_paths[tier] = path

    raw_by_split: Dict[str, list[dict[str, Any]]] = {}
    prepared_by_split: Dict[str, list[dict[str, Any]]] = {}
    hours_by_split: Dict[str, float] = {}
    for split in SPLITS:
        raw = _read_split(parquet_path, split)
        raw_by_split[split] = raw
        hours_by_split[split] = active_hours(raw)
        prepared_by_split[split] = prepare_v2_rows(
            raw, bundle=bundle, policy=matcher_policy
        )

    report: Dict[str, Any] = {
        "asset": asset,
        "parquet": str(parquet_path),
        "payout": payout,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "search_policy_path": str(SEARCH_POLICY_PATH),
        "role": "read-only post-freeze validation; live is report-only",
        "splits": {
            split: {
                "raw_rows": len(raw_by_split[split]),
                "matched_rows": len(prepared_by_split[split]),
                "active_hours": hours_by_split[split],
            }
            for split in SPLITS
        },
        "profiles": {},
        "written_by_validation": False,
    }
    live_min = int(
        (policy.get("live_validation") or {}).get(
            "warning_min_decided", MIN_LIVE_DECIDED_WARNING
        )
    )
    for tier, calibration in profiles.items():
        bands = list(calibration.probability_bands)
        gate = calibration.context_card_gate.to_dict()
        condition_risk = dict(calibration.condition_risk)
        results: Dict[str, Any] = {}
        for split in SPLITS:
            stats = simulate_v2(
                prepared_by_split[split],
                calibration=calibration.profile_calibration,
                bands=bands,
                gate=gate,
                cooldown_seconds=float(calibration.signal_cooldown_seconds),
                condition_risk=condition_risk,
                allowed_families=calibration.allowed_families,
                payout=payout,
                use_oof=False,
                hours=hours_by_split[split],
            )
            results[split] = _compact(split, stats)
        holdout = results["holdout"]
        live = results["live_validation"]
        holdout_min = int(
            (
                (policy.get("tiers") or {}).get(tier) or {}
            ).get("min_holdout_decided", TIER_HOLDOUT_MIN.get(tier, 0))
        )
        report["profiles"][tier] = {
            "profile_id": tier,
            "profile_path": str(profile_paths[tier]),
            "profile_sha256": _sha256(profile_paths[tier]),
            "calibration_id": calibration.profile_calibration.get("calibration_id"),
            "calibration_sha256": calibration.profile_calibration.get(
                "calibration_sha256"
            ),
            "splits": results,
            "usability": {
                "holdout_min_decided": holdout_min,
                "holdout_decided": int(holdout.get("decided") or 0),
                "holdout_meets_min": int(holdout.get("decided") or 0)
                >= holdout_min,
                "live_min_decided_warning": live_min,
                "live_decided": int(live.get("decided") or 0),
                "live_warning": int(live.get("decided") or 0) < live_min,
                "live_role": "report_only",
            },
        }

    if write:
        report_dir = ANALYSIS_ROOT / asset
        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / "profile_validation.json").write_text(
            json.dumps(report, indent=2, sort_keys=True, default=str) + "\n",
            encoding="utf-8",
        )
        lines = [
            f"# Manual v2 profile validation — {asset}",
            "",
            f"Source `{parquet_path}`; payout {payout}. "
            "Post-freeze read-only validation; holdout Dec 11 and live Dec 14–15.",
            "No selection, calibration, or thresholds were changed here.",
            "",
            "| Tier | Split | Trades/h | Decided | Win% | EV | EV lower | Max DD | Streak |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for tier in TIERS:
            entry = report["profiles"].get(tier)
            if not entry:
                lines.append(f"| {tier} | — | missing profile | | | | | | |")
                continue
            for split in SPLITS:
                m = entry["splits"][split]
                wr = "n/a" if m.get("win_rate") is None else f"{m['win_rate']*100:.1f}%"
                lines.append(
                    f"| {tier} | {split} | {m.get('trades_per_hour')} | "
                    f"{m.get('decided')} | {wr} | {m.get('ev')} | "
                    f"{m.get('ev_lower')} | {m.get('max_drawdown')} | "
                    f"{m.get('max_losing_streak')} |"
                )
        lines.extend(
            [
                "",
                "Usability checks:",
                "",
                "| Tier | Holdout decided / min | Holdout meets | Live decided | Live warning (<30) |",
                "|---|---:|---|---:|---|",
            ]
        )
        for tier in TIERS:
            entry = report["profiles"].get(tier)
            if not entry:
                continue
            u = entry["usability"]
            lines.append(
                f"| {tier} | {u['holdout_decided']} / {u['holdout_min_decided']} | "
                f"{'yes' if u['holdout_meets_min'] else 'no'} | "
                f"{u['live_decided']} | {'yes' if u['live_warning'] else 'no'} |"
            )
        lines.extend(
            [
                "",
                "Promotion remains a manual user decision; live validation is report-only.",
            ]
        )
        (report_dir / "profile_validation.md").write_text(
            "\n".join(lines) + "\n", encoding="utf-8"
        )
    return report


__all__ = ["validate_profiles"]
