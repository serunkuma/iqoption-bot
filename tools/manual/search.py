"""V2 manual profile search over discovery only.

The shared v2 playbook/scorecard is neutral.  Asset calibration (probability
table + family offsets) and each tiered profile are fitted and selected from
day-blocked out-of-fold discovery rows only.  Holdout (Dec 11) and live
validation (Dec 14-15) are never loaded here; use ``tools manual
validate-profiles`` after the search has frozen its profiles.
"""

from __future__ import annotations

import json
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from tools.manual.v2_profiles import (
    ASSETS,
    ANALYSIS_ROOT,
    BREAKEVEN,
    DEFAULT_PARQUET,
    GLOBAL_ACTION_FLOORS,
    MANUAL_CONFIG_ROOT,
    MIN_OOF_DECIDED,
    SPLIT_DATES,
    TIER_DD,
    TIER_HOLDOUT_MIN,
    TIER_RATES,
    TIER_STREAK,
    active_hour_breakdown,
    active_hours_for_split,
    all_event_families,
    band_derivation_v2,
    bands_from_floor,
    calibration_audit,
    canonical_json_sha,
    condition_metrics,
    condition_policy_v2,
    default_parquet_for,
    fit_calibration,
    FAMILY_OFFSET_MODE_STABLE,
    load_search_policy,
    load_v2_bundle_policy,
    make_profile_payload,
    prepare_v2_rows,
    search_policy_document,
    search_policy_path,
    simulate_v2,
    write_search_policy,
)
from tools.manual.v2_profiles import GATE_GRID, PAYOUT, _wilson

COOLDOWN_GRID = (45.0, 60.0, 75.0)
ALLOW_THRESHOLDS = (0.54, 0.53, 0.52, 0.51, 0.50)
CAUTIOUS_THRESHOLDS = (0.50, 0.48, 0.0)
RISK_GRID = (
    (3.0, 2),
    (3.0, 3),
    (5.0, 3),
    (5.0, 5),
    (8.0, 4),
    (8.0, 5),
    (12.0, 4),
    (12.0, 6),
    (20.0, 6),
    (22.0, 7),
    (35.0, 9),
)


def _policy_candidates(
    metrics: Mapping[str, Mapping[str, Any]]
) -> List[Dict[str, Any]]:
    seen: Dict[Tuple[Tuple[str, str], ...], Dict[str, Any]] = {}
    for allow_t in ALLOW_THRESHOLDS:
        for cautious_t in CAUTIOUS_THRESHOLDS:
            if cautious_t > allow_t:
                continue
            actions: Dict[str, str] = {}
            for key, metric in metrics.items():
                win_rate = float(metric["win_rate"])
                if win_rate >= allow_t:
                    actions[key] = "allow"
                elif win_rate >= cautious_t:
                    actions[key] = "cautious"
                else:
                    actions[key] = "wait"
            signature = tuple(sorted(actions.items()))
            if signature in seen:
                continue
            counts = defaultdict(int)
            for action in actions.values():
                counts[action] += 1
            seen[signature] = {
                "name": f"allow>={allow_t}|cautious>={cautious_t}",
                "allow_threshold": allow_t,
                "cautious_threshold": cautious_t,
                "actions": actions,
                "counts": dict(counts),
            }
    return list(seen.values())


def _read_discovery(parquet_path: Path):
    import pandas as pd

    try:
        frame = pd.read_parquet(
            parquet_path, filters=[("split", "==", "discovery")]
        )
    except Exception:
        frame = pd.read_parquet(parquet_path)
        if "split" in frame.columns:
            frame = frame[frame["split"] == "discovery"].copy()
    return frame.to_dict("records")


def _metrics_for_tier(metrics: Mapping[str, Any], tier: str) -> bool:
    rate = float(metrics.get("trades_per_hour") or 0.0)
    lo, hi = TIER_RATES[tier]
    return (
        int(metrics.get("decided") or 0) >= MIN_OOF_DECIDED
        and lo <= rate <= hi
        and abs(float(metrics.get("max_drawdown") or 0.0)) <= TIER_DD[tier]
        and int(metrics.get("max_losing_streak") or 0) <= TIER_STREAK[tier]
    )


def _candidate_key(metrics: Mapping[str, Any]) -> Tuple[float, float, int, float]:
    return (
        -float(metrics.get("ev_lower") or -9.0),
        abs(float(metrics.get("max_drawdown") or 0.0)),
        int(metrics.get("max_losing_streak") or 0),
        -float(metrics.get("trades_per_hour") or 0.0),
    )


def _profile_record(
    *,
    tier: str,
    candidate: Mapping[str, Any],
    selected_metrics: Mapping[str, Any],
) -> Dict[str, Any]:
    return {
        "profile_id": tier,
        "feasible": True,
        "policy": candidate["policy"],
        "allow_threshold": candidate["allow_threshold"],
        "cautious_threshold": candidate["cautious_threshold"],
        "gate_index": candidate["gate_index"],
        "gate": candidate["gate"],
        "cooldown_seconds": candidate["cooldown_seconds"],
        "risk_budget": dict(candidate["risk_budget"]),
        "condition_action_counts": dict(candidate["condition_action_counts"]),
        "discovery_oof": dict(selected_metrics),
        "tier_constraints": {
            "active_trades_per_hour": list(TIER_RATES[tier]),
            "max_drawdown_usd": TIER_DD[tier],
            "max_losing_streak": TIER_STREAK[tier],
            "min_decided": MIN_OOF_DECIDED,
            "min_holdout_decided": TIER_HOLDOUT_MIN[tier],
        },
        "promotion": {
            "status": "review_required",
            "note": (
                "Selection used day-blocked OOF discovery only; holdout/live "
                "validation is report-only and user manually promotes."
            ),
        },
    }


def search_profiles(
    parquet_path: Optional[Path] = None,
    *,
    asset: str = "XAUUSD_op",
    payout: float = PAYOUT,
    top_base_per_tier: int = 5,
    report_write: bool = True,
    write_profiles: bool = False,
) -> Dict[str, Any]:
    """Search three tiered v2 profiles; selection uses discovery OOF only."""
    del top_base_per_tier
    asset = str(asset)
    parquet_path = Path(parquet_path) if parquet_path is not None else default_parquet_for(asset)
    policy_payload = load_search_policy(asset)
    if str(policy_payload.get("asset") or asset) != asset:
        raise ValueError(
            f"search policy asset {policy_payload.get('asset')!r} does not match {asset!r}"
        )
    raw_discovery = _read_discovery(parquet_path)
    if not raw_discovery:
        raise ValueError("parquet has no discovery rows")
    row_asset = str(raw_discovery[0].get("asset") or asset)
    if row_asset != asset:
        raise ValueError(
            f"parquet asset {row_asset!r} does not match requested asset {asset!r}"
        )
    coverage_breakdown = active_hour_breakdown(asset, "discovery", policy_payload)
    if coverage_breakdown["files_missing"]:
        raise ValueError(
            "missing discovery tick coverage files: "
            + ", ".join(coverage_breakdown["files_missing"])
        )
    if coverage_breakdown["active_hours"] <= 0:
        raise ValueError("no active hours computed for discovery coverage")
    discovery_active_hours = float(coverage_breakdown["active_hours"])
    bundle, matcher_policy = load_v2_bundle_policy()
    playbooks = sorted(
        list(bundle.playbook.get("playbooks") or []),
        key=lambda item: (int(item.get("priority", 999) or 999), str(item.get("id") or "")),
    )
    playbook_ids = [str(item["id"]) for item in playbooks]
    prepared_all = prepare_v2_rows(
        raw_discovery, bundle=bundle, policy=matcher_policy
    )
    if not prepared_all:
        raise ValueError("no discovery rows matched a v2 playbook")
    offset_mode = str(
        ((policy_payload.get("calibration") or {}).get("family_offset_mode"))
        or FAMILY_OFFSET_MODE_STABLE
    )
    calibration, rows = fit_calibration(
        prepared_all,
        asset=asset,
        playbook_ids=playbook_ids,
        total_max=int(bundle.scorecard.get("total_max_score") or 15),
        offsets_mode=offset_mode,
    )
    audit = calibration_audit(calibration, rows, breakeven=BREAKEVEN)
    metrics = condition_metrics(rows, payout=payout)
    policies = _policy_candidates(metrics)
    bands = bands_from_floor(BREAKEVEN)
    band_derivation = band_derivation_v2(BREAKEVEN, payout=payout)
    allowed_families = all_event_families()

    # Cap grid to a deterministic, moderately sized set if many unique
    # condition partitions are generated.
    if len(policies) > 24:
        policies = sorted(
            policies,
            key=lambda item: (
                -int(item["counts"].get("allow", 0)),
                item["name"],
            ),
        )[:24]

    tiers = ("conservative", "balanced", "aggressive")
    feasible_candidates: Dict[str, List[Dict[str, Any]]] = {tier: [] for tier in tiers}
    evaluated = 0
    above_floor_rows = int(audit.get("oof_high_tail_predicted_rows") or 0)
    search_gate_ready = bool(audit.get("ready_for_search"))
    # If no discovery OOF probability clears break-even, no profile can trade
    # under the no-below-break-even band rule.  Still evaluate once so the
    # report carries the exact zero metrics and remains honest.
    search_runs: List[Tuple[Dict[str, Any], int, float, Tuple[float, int]]] = []
    for policy in policies:
        for gate_index in range(len(GATE_GRID)):
            for cooldown in COOLDOWN_GRID:
                for dd_budget, streak_budget in RISK_GRID:
                    search_runs.append(
                        (policy, gate_index, float(cooldown), (float(dd_budget), int(streak_budget)))
                    )
    # Avoid explosive duplicate work for identical policy signatures.
    seen_condition_payloads: Dict[str, Dict[str, Any]] = {}
    for run_index, (policy, gate_index, cooldown, risk_budget) in enumerate(search_runs):
        if not search_gate_ready:
            break
        cache_key = canonical_json_sha(
            {
                "actions": policy["actions"],
                "risk_budget": risk_budget,
                "pmin": BREAKEVEN,
            }
        )
        condition_risk = seen_condition_payloads.get(cache_key)
        if condition_risk is None:
            condition_risk = condition_policy_v2(
                metrics,
                policy["actions"],
                pmin=BREAKEVEN,
                payout=payout,
                dd_budget=risk_budget[0],
                streak_budget=risk_budget[1],
                allow_threshold=policy["allow_threshold"],
                cautious_threshold=policy["cautious_threshold"],
            )
            seen_condition_payloads[cache_key] = condition_risk
        gate = GATE_GRID[gate_index]
        stats = simulate_v2(
            rows,
            calibration=calibration,
            bands=bands,
            gate=gate,
            cooldown_seconds=cooldown,
            condition_risk=condition_risk,
            allowed_families=allowed_families,
            payout=payout,
            use_oof=True,
            hours=discovery_active_hours,
            scorecard=bundle.scorecard,
            playbooks=playbooks,
        )
        evaluated += 1
        compact = {
            key: value
            for key, value in stats.items()
            if key not in ("trades_detail", "conditions")
        }
        candidate = {
            "policy": policy["name"],
            "allow_threshold": policy["allow_threshold"],
            "cautious_threshold": policy["cautious_threshold"],
            "policy_actions": dict(policy["actions"]),
            "condition_action_counts": dict(policy["counts"]),
            "gate_index": gate_index,
            "gate": dict(gate),
            "cooldown_seconds": cooldown,
            "risk_budget": {
                "max_drawdown_usd": risk_budget[0],
                "max_losing_streak": risk_budget[1],
            },
            "condition_risk": condition_risk,
            "metrics": compact,
        }
        for tier in tiers:
            if _metrics_for_tier(compact, tier):
                feasible_candidates[tier].append(candidate)

    for tier in tiers:
        feasible_candidates[tier].sort(key=lambda item: _candidate_key(item["metrics"]))

    selected: Dict[str, Optional[Dict[str, Any]]] = {}
    previous_rate: Optional[float] = None
    for tier in tiers:
        chosen: Optional[Dict[str, Any]] = None
        for candidate in feasible_candidates[tier]:
            rate = float(candidate["metrics"].get("trades_per_hour") or 0.0)
            if previous_rate is not None and rate <= previous_rate:
                continue
            chosen = candidate
            previous_rate = rate
            break
        selected[tier] = chosen

    calibration_for_profile = dict(calibration)
    report: Dict[str, Any] = {
        "asset": asset,
        "parquet": str(parquet_path),
        "payout": payout,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "search_policy_path": str(search_policy_path(asset)),
        "search_policy_sha256": str(
            policy_payload.get("policy_sha256")
            or canonical_json_sha(policy_payload)
        ),
        "discovery": {
            "raw_rows": len(raw_discovery),
            "matched_rows": len(rows),
            "active_hours": discovery_active_hours,
            "active_hour_coverage": coverage_breakdown,
            "oof_probability_above_breakeven_rows": above_floor_rows,
        },
        "calibration_audit": audit,
        "search_gate": {
            "ready": search_gate_ready,
            "failures": list(audit.get("failures") or []),
        },
        "calibration": {
            "calibration_id": calibration.get("calibration_id"),
            "calibration_sha256": calibration.get("calibration_sha256"),
            "family_offsets": dict(calibration.get("family_offsets") or {}),
            "probabilities_by_total": dict(
                calibration.get("probabilities_by_total") or {}
            ),
            "day_blocked_oof": {
                key: value
                for key, value in (calibration.get("day_blocked_oof") or {}).items()
                if key not in ("folds", "final_table_fit")
            },
        },
        "tiers": {
            tier: {
                "active_trades_per_hour": list(TIER_RATES[tier]),
                "max_discovery_oof_drawdown_usd": TIER_DD[tier],
                "max_discovery_oof_losing_streak": TIER_STREAK[tier],
                "min_discovery_oof_decided": MIN_OOF_DECIDED,
                "min_holdout_decided": TIER_HOLDOUT_MIN[tier],
            }
            for tier in tiers
        },
        "noise": {
            "condition_policy_candidates": len(policies),
            "search_runs": len(search_runs),
            "evaluated_runs": evaluated,
        },
        "profiles": {},
        "profile_payloads": {},
        "written_profiles": {},
    }
    for tier in tiers:
        chosen = selected[tier]
        if chosen is None:
            report["profiles"][tier] = {
                "profile_id": tier,
                "feasible": False,
                "reason": (
                    "no discovery OOF candidate met hard constraints, all-family "
                    "fixed rule, break-even floors, and strict tier rate ordering"
                    if search_gate_ready
                    else "calibration/preflight gate failed: "
                    + "; ".join(audit.get("failures") or [])
                ),
            }
            continue
        record = _profile_record(
            tier=tier,
            candidate=chosen,
            selected_metrics=chosen["metrics"],
        )
        report["profiles"][tier] = record
        payload = make_profile_payload(
            asset=asset,
            tier=tier,
            calibration=calibration_for_profile,
            bands=bands,
            band_derivation=band_derivation,
            condition_risk=chosen["condition_risk"],
            gate=chosen["gate"],
            cooldown_seconds=chosen["cooldown_seconds"],
            allowed_families=allowed_families,
            fit_metadata={
                "source_parquet": str(parquet_path),
                "source_split": "discovery",
                "source_provenance": "synthetic_5s",
                "discovery_rows_raw": len(raw_discovery),
                "discovery_rows_matched": len(rows),
                "active_hours": discovery_active_hours,
                "active_hour_coverage": {
                    key: value
                    for key, value in coverage_breakdown.items()
                    if key not in ("coverage",)
                },
                "payout": payout,
                "breakeven": BREAKEVEN,
                "search_policy_sha256": str(
                    policy_payload.get("policy_sha256")
                    or canonical_json_sha(policy_payload)
                ),
                "calibration_audit": audit,
                "calibration_id": calibration_for_profile.get("calibration_id"),
                "calibration_sha256": calibration_for_profile.get(
                    "calibration_sha256"
                ),
                "condition_policy": chosen["policy"],
                "condition_risk_budget": chosen["risk_budget"],
                "target_trade_rate_per_hour": list(TIER_RATES[tier]),
                "target_risk_limits": {
                    "max_drawdown_usd": TIER_DD[tier],
                    "max_losing_streak": TIER_STREAK[tier],
                },
                "min_holdout_decided": TIER_HOLDOUT_MIN[tier],
                "discovery_oof": chosen["metrics"],
                "promotion": record["promotion"],
            },
        )
        report["profile_payloads"][tier] = payload

    if report_write:
        report_dir = ANALYSIS_ROOT / asset
        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / "profile_search.json").write_text(
            json.dumps(
                {k: v for k, v in report.items() if k != "profile_payloads"},
                indent=2,
                sort_keys=True,
                default=str,
            )
            + "\n",
            encoding="utf-8",
        )
        lines = [
            f"# Manual v2 profile search — {asset}",
            "",
            f"Source: `{parquet_path}`; payout {payout}; break-even {BREAKEVEN}.",
            f"Discovery only: {len(raw_discovery)} raw rows, {len(rows)} matched; "
            f"{discovery_active_hours:.1f} active hours; "
            f"{above_floor_rows} OOF rows with probability >= break-even.",
            f"Calibration `{calibration.get('calibration_id')}`; OOF Brier "
            f"{report['calibration']['day_blocked_oof'].get('brier')}; "
            f"family offsets: {report['calibration']['family_offsets']}.",
            "",
            "Selection used day-blocked OOF discovery only. Holdout and live "
            "are not read by this search and must be evaluated once with "
            "`tools manual validate-profiles`.",
            "",
            "| Tier | Feasible | Trades/h | OOF decided | Win% | EV | EV lower | Max DD | Streak |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for tier in tiers:
            record = report["profiles"][tier]
            if not record.get("feasible"):
                lines.append(f"| {tier} | no | — | — | — | — | — | — | — |")
                continue
            m = record["discovery_oof"]
            win_rate = m.get("win_rate")
            win_text = "n/a" if win_rate is None else f"{win_rate*100:.1f}%"
            lines.append(
                f"| {tier} | yes | {m.get('trades_per_hour')} | {m.get('decided')} | "
                f"{win_text} | "
                f"{m.get('ev')} | {m.get('ev_lower')} | {m.get('max_drawdown')} | "
                f"{m.get('max_losing_streak')} |"
            )
        lines.extend(
            [
                "",
                "Promotion is user-reviewed from holdout/live validation; no profile is auto-promoted.",
            ]
        )
        (report_dir / "profile_search.md").write_text(
            "\n".join(lines) + "\n", encoding="utf-8"
        )

    if write_profiles:
        for tier, payload in report["profile_payloads"].items():
            out_path = MANUAL_CONFIG_ROOT / asset / f"{tier}.json"
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(
                json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
            report["written_profiles"][tier] = str(out_path)
    return report


__all__ = ["search_profiles", "write_search_policy"]


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--parquet", default=str(DEFAULT_PARQUET))
    parser.add_argument("--payout", type=float, default=PAYOUT)
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    result = search_profiles(
        Path(args.parquet), payout=args.payout, write_profiles=args.write
    )
    print(json.dumps(result["profiles"], indent=2, sort_keys=True, default=str))
