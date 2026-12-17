"""Read-only holdout/live validation for frozen v2 manual profiles."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from tools.manual.v2_profiles import PAYOUT
from tools.manual.v2_profiles import (
    ANALYSIS_ROOT,
    BREAKEVEN,
    DEFAULT_PARQUET,
    MANUAL_CONFIG_ROOT,
    MIN_LIVE_DECIDED_WARNING,
    FAMILY_OFFSET_MODE_STABLE,
    SPLIT_DATES,
    TIER_HOLDOUT_MIN,
    active_hour_breakdown,
    active_hours_for_split,
    calibration_audit,
    default_parquet_for,
    fit_calibration,
    load_search_policy,
    load_v2_bundle_policy,
    profile_to_calibration,
    prepare_v2_rows,
    search_policy_path,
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
    parquet_path: Optional[Path] = None,
    *,
    asset: str = "XAUUSD_op",
    payout: float = PAYOUT,
    write: bool = True,
) -> Dict[str, Any]:
    """Evaluate frozen profiles on holdout/live once (report-only, no tuning)."""
    asset = str(asset)
    parquet_path = Path(parquet_path) if parquet_path is not None else default_parquet_for(asset)
    policy = load_search_policy(asset)
    if str(policy.get("asset") or asset) != asset:
        raise ValueError(
            f"search policy asset {policy.get('asset')!r} does not match {asset!r}"
        )
    bundle, matcher_policy = load_v2_bundle_policy()
    playbooks = sorted(
        list(bundle.playbook.get("playbooks") or []),
        key=lambda item: (int(item.get("priority", 999) or 999), str(item.get("id") or "")),
    )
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
    coverage_by_split: Dict[str, Dict[str, Any]] = {}
    for split in SPLITS:
        raw = _read_split(parquet_path, split)
        raw_by_split[split] = raw
        breakdown = active_hour_breakdown(asset, split, policy)
        coverage_by_split[split] = breakdown
        if breakdown.get("files_missing"):
            raise ValueError(
                f"missing {split} coverage files: "
                + ", ".join(breakdown["files_missing"])
            )
        if float(breakdown.get("active_hours") or 0.0) <= 0:
            raise ValueError(f"no active hours for asset {asset} split {split}")
        hours_by_split[split] = float(breakdown["active_hours"])
        prepared_by_split[split] = prepare_v2_rows(
            raw, bundle=bundle, policy=matcher_policy
        )

    report: Dict[str, Any] = {
        "asset": asset,
        "parquet": str(parquet_path),
        "payout": payout,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "search_policy_path": str(search_policy_path(asset)),
        "role": "read-only post-freeze validation; live is report-only",
        "splits": {
            split: {
                "raw_rows": len(raw_by_split[split]),
                "matched_rows": len(prepared_by_split[split]),
                "active_hours": hours_by_split[split],
                "active_hour_coverage": coverage_by_split[split],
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
                scorecard=bundle.scorecard,
                playbooks=playbooks,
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
            "Post-freeze read-only validation on policy dates: "
            f"discovery {', '.join((policy.get('splits') or {}).get('discovery') or [])}; "
            f"holdout {', '.join((policy.get('splits') or {}).get('holdout') or [])}; "
            f"live {', '.join((policy.get('splits') or {}).get('live_validation') or [])}.",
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


def check_search(
    asset: str,
    *,
    parquet_path: Optional[Path] = None,
    payout: float = PAYOUT,
) -> Dict[str, Any]:
    """Read-only preflight for one asset manual-profile search."""
    import pandas as pd

    asset = str(asset)
    reasons: list[str] = []
    parquet = (
        Path(parquet_path)
        if parquet_path is not None
        else default_parquet_for(asset)
    )
    report: Dict[str, Any] = {
        "asset": asset,
        "parquet": str(parquet),
        "payout": payout,
        "policy_path": str(search_policy_path(asset)),
        "ready": False,
        "reasons": reasons,
        "splits": {},
        "coverage": {},
        "discovery": {},
        "infrastructure_ready": False,
        "calibration_audit": {},
    }
    try:
        policy = load_search_policy(asset)
    except Exception as exc:
        reasons.append(f"policy: {exc}")
        return report
    if str(policy.get("asset") or asset) != asset:
        reasons.append(
            f"policy asset {policy.get('asset')!r} does not match requested {asset!r}"
        )
    if not parquet.is_file():
        reasons.append(f"missing discovery parquet: {parquet}")
    else:
        try:
            frame = pd.read_parquet(
                parquet, columns=["split", "day", "asset"]
            )
            if len(frame) and str(frame.iloc[0]["asset"]) != asset:
                reasons.append(
                    f"parquet asset {frame.iloc[0]['asset']!r} does not match {asset!r}"
                )
            actual_days = {
                str(split): sorted({str(day) for day in group["day"].dropna()})
                for split, group in frame.groupby("split")
            }
            expected_days = {
                split: sorted(str(day) for day in dates)
                for split, dates in (policy.get("splits") or {}).items()
            }
            for split in SPLITS:
                actual = actual_days.get(split, [])
                expected = expected_days.get(split, [])
                report["splits"][split] = {
                    "actual_days": actual,
                    "expected_days": expected,
                    "matches": actual == expected,
                }
                if actual != expected:
                    reasons.append(
                        f"{split} days {actual} do not match policy {expected}"
                    )
        except Exception as exc:
            reasons.append(f"parquet split check failed: {exc}")

    for split in SPLITS:
        try:
            breakdown = active_hour_breakdown(asset, split, policy)
            report["coverage"][split] = breakdown
            if breakdown.get("files_missing"):
                reasons.append(
                    f"{split} missing coverage files: {breakdown['files_missing']}"
                )
            if breakdown.get("missing_dates"):
                reasons.append(
                    f"{split} coverage missing dates: {breakdown['missing_dates']}"
                )
            if float(breakdown.get("active_hours") or 0.0) <= 0:
                reasons.append(f"{split} has no active hours")
        except Exception as exc:
            report["coverage"][split] = {"error": str(exc)}
            reasons.append(f"{split} coverage: {exc}")

    report["infrastructure_ready"] = not reasons
    if parquet.is_file():
        try:
            discovery_rows = _read_split(parquet, "discovery")
            bundle, matcher_policy = load_v2_bundle_policy()
            playbooks = sorted(
                list(bundle.playbook.get("playbooks") or []),
                key=lambda item: (
                    int(item.get("priority", 999) or 999),
                    str(item.get("id") or ""),
                ),
            )
            prepared = prepare_v2_rows(
                discovery_rows, bundle=bundle, policy=matcher_policy
            )
            if not prepared:
                reasons.append("no discovery rows matched a v2 playbook")
            else:
                offset_mode = str(
                    ((policy.get("calibration") or {}).get("family_offset_mode"))
                    or FAMILY_OFFSET_MODE_STABLE
                )
                calibration, rows = fit_calibration(
                    prepared,
                    asset=asset,
                    playbook_ids=[str(pb["id"]) for pb in playbooks],
                    total_max=int(bundle.scorecard.get("total_max_score") or 15),
                    offsets_mode=offset_mode,
                )
                audit_config = policy.get("calibration_audit") or {}
                audit = calibration_audit(
                    calibration,
                    rows,
                    breakeven=BREAKEVEN,
                    min_high_tail_decided=int(
                        audit_config.get("min_high_tail_decided", 30)
                    ),
                    min_high_tail_days=int(
                        audit_config.get("min_high_tail_support_days", 2)
                    ),
                )
                reasons.extend(audit.get("failures") or [])
                probs = [
                    float(row.get("_v2_oof_probability") or 0.0)
                    for row in rows
                ]
                table_values = [
                    float(value)
                    for value in (calibration.get("probabilities_by_total") or {}).values()
                ]
                above = int(audit.get("oof_high_tail_predicted_rows") or 0)
                report["calibration_audit"] = audit
                report["discovery"] = {
                    "raw_rows": len(discovery_rows),
                    "matched_rows": len(rows),
                    "active_hours": float(
                        (report["coverage"].get("discovery") or {}).get(
                            "active_hours", 0.0
                        )
                        or 0.0
                    ),
                    "calibration_id": calibration.get("calibration_id"),
                    "calibration_sha256": calibration.get("calibration_sha256"),
                    "family_offset_mode": offset_mode,
                    "table_min_probability": min(table_values) if table_values else None,
                    "table_max_probability": max(table_values) if table_values else None,
                    "final_table_clears_breakeven": audit.get(
                        "final_table_clears_breakeven"
                    ),
                    "max_oof_probability": max(probs) if probs else None,
                    "oof_probability_above_breakeven_rows": above,
                    "oof_high_tail_realized_win_rate": audit.get(
                        "oof_high_tail_realized_win_rate"
                    ),
                    "oof_high_tail_support_days": audit.get(
                        "oof_high_tail_support_days"
                    ),
                    "oof_high_tail_supported": audit.get(
                        "oof_high_tail_supported"
                    ),
                    "family_offsets": dict(calibration.get("family_offsets") or {}),
                    "offsets_stable": audit.get("offsets_stable"),
                    "calibration_clears_breakeven": bool(
                        audit.get("ready_for_search")
                    ),
                    "gate_failures": list(audit.get("failures") or []),
                }
        except Exception as exc:
            reasons.append(f"discovery calibration preflight failed: {exc}")

    report["ready_for_search"] = not reasons
    report["ready"] = not reasons
    return report


__all__ = ["check_search", "validate_profiles"]
