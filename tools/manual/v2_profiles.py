"""V2 manual profile calibration, simulation, search, and validation helpers.

The shared v2 playbook/scorecard is neutral.  Asset-specific probabilities and
family offsets live in the profile ``calibration`` block, fitted on discovery
only with day-blocked out-of-fold evaluation.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter, defaultdict, deque
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from engines.risk.condition import (
    cautious_policy_failures,
    condition_candidate_keys,
    condition_entry,
    condition_facts,
    condition_wait_status,
    new_condition_state,
    record_realized_outcome,
    record_shadow_outcome,
    resolve_condition,
    roll_condition_day,
)
from engines.signal.event_driven.manual_decision import (
    OPEN_TRADE_SECONDS,
    classify_probability_band,
    cooldown_active,
    cooldown_key,
    evaluate_candidate,
    evaluate_candidate_vetoes,
    profile_probability_from_total,
    resolve_candidate_band,
    select_candidate_playbook,
)
from engines.signal.event_driven.playbook_matcher import (
    load_bundle,
    load_matcher_policy,
)
from engines.signal.event_driven.scorecard_v2 import (
    CANONICAL_BAND_IDS,
    CANONICAL_BAND_SPECS,
    PROFILE_CALIBRATION_METHOD,
    SCORECARD_V2_SCHEMA_VERSION,
    score_axes_v2,
    family_offset_v2,
    validate_profile_band_table,
    validate_profile_calibration,
)
from engines.market.schedule import TradingSchedule

PAYOUT = 0.86

ROOT = Path(__file__).resolve().parents[2]
BUNDLE_ROOT = ROOT / "config" / "playbooks" / "v2"
MANUAL_CONFIG_ROOT = ROOT / "config" / "manual"
ANALYSIS_ROOT = ROOT / "data" / "analysis" / "manual"
ASSETS: Tuple[str, ...] = (
    "XAUUSD_op",
    "US2000_N",
    "USSPX500_N",
    "USOUSD_op",
    "DXY",
)
SPLIT_DATES: Dict[str, Dict[str, List[str]]] = {
    "XAUUSD_op": {
        "discovery": ["2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10"],
        "holdout": ["2026-12-11"],
        "live_validation": ["2026-12-14", "2026-12-15"],
    },
    "US2000_N": {
        "discovery": ["2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10"],
        "holdout": ["2026-12-11"],
        "live_validation": ["2026-12-14", "2026-12-15"],
    },
    "USSPX500_N": {
        "discovery": ["2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"],
        "holdout": ["2026-12-14"],
        "live_validation": ["2026-12-14"],
    },
    "USOUSD_op": {
        "discovery": ["2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"],
        "holdout": ["2026-12-14"],
        "live_validation": ["2026-12-14"],
    },
    "DXY": {
        "discovery": ["2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"],
        "holdout": ["2026-12-14"],
        "live_validation": ["2026-12-14"],
    },
}


def default_parquet_for(asset: str) -> Path:
    return ROOT / "data" / "playbooks" / "v1" / "discovery" / f"{asset}.parquet"


DEFAULT_PARQUET = default_parquet_for("XAUUSD_op")

TABLE_PRIOR_STRENGTH = 20.0
FAMILY_OFFSET_MIN_SUPPORT = 200
FAMILY_OFFSET_MIN_DAYS = 3
FAMILY_OFFSET_MIN_BRIER_GAIN = 0.001
OFFSET_RANGE = tuple(range(-3, 4))

BREAKEVEN = round(1.0 / (1.0 + PAYOUT), 6)
GLOBAL_ACTION_FLOORS = (0.537634, 0.555, 0.570, 0.585, 0.600, 0.620, 0.650)

TIER_RATES = {
    "conservative": (10.0, 15.0),
    "balanced": (12.0, 18.0),
    "aggressive": (12.0, 24.0),
}
TIER_DD = {"conservative": 12.0, "balanced": 22.0, "aggressive": 35.0}
TIER_STREAK = {"conservative": 5, "balanced": 7, "aggressive": 9}
TIER_HOLDOUT_MIN = {"conservative": 220, "balanced": 260, "aggressive": 300}
MIN_OOF_DECIDED = 300
MIN_LIVE_DECIDED_WARNING = 30

GATE_GRID = (
    {
        "enabled": True,
        "veto_auction_states": ["unclear"],
        "veto_volatility_states": [],
        "veto_short_term_structures": [],
        "veto_against_180s_trend": False,
        "require_180s_walk": False,
    },
    {
        "enabled": True,
        "veto_auction_states": ["unclear"],
        "veto_volatility_states": ["dead"],
        "veto_short_term_structures": [],
        "veto_against_180s_trend": False,
        "require_180s_walk": True,
    },
    {
        "enabled": True,
        "veto_auction_states": ["unclear", "trend"],
        "veto_volatility_states": ["dead"],
        "veto_short_term_structures": [],
        "veto_against_180s_trend": True,
        "require_180s_walk": True,
    },
    {
        "enabled": True,
        "veto_auction_states": ["unclear"],
        "veto_volatility_states": ["dead"],
        "veto_short_term_structures": [],
        "veto_against_180s_trend": True,
        "require_180s_walk": True,
    },
)


def _truthy(value: Any) -> Optional[bool]:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, float) and math.isnan(value):
        return None
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "1", "yes"):
            return True
        if text in ("false", "0", "no"):
            return False
        return None
    return bool(value)


def _wilson(
    wins: int, n: int, z: float = 1.96
) -> Tuple[Optional[float], Optional[float]]:
    if n <= 0:
        return None, None
    p = wins / n
    denominator = 1.0 + z * z / n
    center = (p + z * z / (2.0 * n)) / denominator
    margin = (
        z * math.sqrt((p * (1.0 - p) + z * z / (4.0 * n)) / n) / denominator
    )
    return max(0.0, center - margin), min(1.0, center + margin)


def _gate_failures(row: Mapping[str, Any], gate: Mapping[str, Any]) -> List[str]:
    if not gate.get("enabled", False):
        return []
    failures: List[str] = []
    auction = row.get("auction_state.label")
    if auction in (gate.get("veto_auction_states") or ()):
        failures.append(f"auction_state_{auction}")
    volatility = row.get("volatility.state")
    if volatility in (gate.get("veto_volatility_states") or ()):
        failures.append(f"volatility_{volatility}")
    structure = row.get("structure.short_term")
    if structure in (gate.get("veto_short_term_structures") or ()):
        failures.append(f"structure_{structure}")
    walk_available = bool(_truthy(row.get("tick_walk_180s.available")))
    if gate.get("require_180s_walk") and not walk_available:
        failures.append("missing_180s_walk")
    if (
        gate.get("veto_against_180s_trend")
        and walk_available
        and bool(_truthy(row.get("tick_walk_180s.against_side")))
    ):
        failures.append("against_180s_trend")
    return failures


def _round(value: Any, digits: int = 6) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return round(number, digits)


def canonical_json_sha(payload: Any) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode(
            "utf-8"
        )
    ).hexdigest()


def search_policy_path(asset: str) -> Path:
    return MANUAL_CONFIG_ROOT / str(asset) / "search-policy.json"


def _history_folder(asset: str) -> str:
    from tools.playbook.templates import ASSET_HISTORY_FOLDER

    return str(ASSET_HISTORY_FOLDER.get(asset, asset))


def _coverage_spec(asset: str, split: str) -> Dict[str, Any]:
    if split in ("discovery", "holdout"):
        folder = _history_folder(asset)
        return {
            "source": "synthetic_tick_file",
            "path": f"data/history/assets/{folder}/synthetic-5s-ticks.csv",
        }
    return {
        "source": "tick_store",
        "root": f"data/ticks/{asset}",
    }


def search_policy_document(asset: str, payout: float = PAYOUT) -> Dict[str, Any]:
    asset = str(asset)
    if asset not in SPLIT_DATES:
        raise ValueError(f"unknown manual-search asset: {asset!r}")
    base = {
        "schema_version": "1.0.0",
        "policy_id": f"manual-profile-search-v2-{asset}",
        "description": (
            "Frozen v2 manual profile search policy for one asset: neutral shared "
            "scorecard, profile-local asset calibration, discovery-only day-blocked "
            "OOF selection, fixed canonical break-even band ladder, hard tier "
            "constraints, and schedule-aware active hours from the coverage source."
        ),
        "asset": asset,
        "payout": payout,
        "breakeven": round(1.0 / (1.0 + payout), 6),
        "splits": {split: list(dates) for split, dates in SPLIT_DATES[asset].items()},
        "active_hour": {
            "definition": "scheduled-open UTC hour with at least one tick",
            "schedule_source": "settings.json lane schedule",
            "coverage": {
                split: _coverage_spec(asset, split)
                for split in ("discovery", "holdout", "live_validation")
            },
        },
        "calibration": {
            "method": "score_beta_binomial_pava_plus_family_offsets",
            "family_offset_mode": FAMILY_OFFSET_MODE_STABLE,
            "family_offsets_enabled": True,
            "table_prior_strength": 20.0,
            "family_offset_range": [-3, 3],
            "family_offset_min_support": FAMILY_OFFSET_MIN_SUPPORT,
            "family_offset_min_days": FAMILY_OFFSET_MIN_DAYS,
            "family_offset_min_brier_gain": FAMILY_OFFSET_STABLE_MIN_BRIER_GAIN,
            "family_offset_stability_min_folds": FAMILY_OFFSET_STABILITY_MIN_FOLDS,
            "fit_split": "discovery",
            "day_blocked_oof": True,
            "offset_note": (
                "Stable family offsets: selected across day-blocked folds, "
                "require the same sign/mode in at least 3 folds, support on "
                ">=3 days, and >=0.002 Brier gain; unstable families forced 0."
            ),
            "note": (
                "Profile-local calibration; shared v2 scorecard/playbook stay neutral."
            ),
        },
        "calibration_audit": {
            "require_final_table_clears_breakeven": True,
            "min_high_tail_decided": AUDIT_MIN_HIGH_TAIL_DECIDED,
            "min_high_tail_support_days": AUDIT_MIN_HIGH_TAIL_DAYS,
            "require_high_tail_realized_win_rate_ge_breakeven": True,
            "require_stable_offsets": True,
            "require_high_tail_support_across_days": True,
        },
        "bands": {
            "canonical_ids": list(CANONICAL_BAND_IDS),
            "thresholds": [0.0, *GLOBAL_ACTION_FLOORS],
            "edge_low_1_floor": BREAKEVEN,
            "profile_thresholds_below_breakeven": False,
            "fixed_canonical_ladder": True,
        },
        "tiers": {
            tier: {
                "active_trades_per_hour": list(TIER_RATES[tier]),
                "max_discovery_oof_drawdown_usd": TIER_DD[tier],
                "max_discovery_oof_losing_streak": TIER_STREAK[tier],
                "min_discovery_oof_decided": MIN_OOF_DECIDED,
                "min_holdout_decided": TIER_HOLDOUT_MIN[tier],
            }
            for tier in ("conservative", "balanced", "aggressive")
        },
        "selection": {
            "families": "all_ten_fixed",
            "allowed_families": all_event_families(),
            "ranking": [
                "higher_oof_ev_wilson_lower_bound",
                "lower_oof_max_drawdown",
                "lower_oof_max_losing_streak",
                "higher_active_trades_per_hour",
            ],
            "weighted_penalty_objective": None,
            "strict_tier_rate_ordering": True,
            "relax_on_infeasible": False,
        },
        "live_validation": {
            "report_only": True,
            "warning_min_decided": MIN_LIVE_DECIDED_WARNING,
        },
        "search_grid": {
            "cooldowns": [45.0, 60.0, 75.0],
            "gate_indices": list(range(len(GATE_GRID))),
            "condition_allow_thresholds": [0.54, 0.53, 0.52, 0.51, 0.50],
            "condition_cautious_thresholds": [0.50, 0.48, 0.0],
            "risk_budgets": [
                [3.0, 2],
                [3.0, 3],
                [5.0, 3],
                [5.0, 5],
                [8.0, 4],
                [8.0, 5],
                [12.0, 4],
                [12.0, 6],
                [20.0, 6],
                [22.0, 7],
                [35.0, 9],
            ],
        },
        "profile_output": f"config/manual/{asset}/{{conservative,balanced,aggressive}}.json",
        "settings_json_write": False,
    }
    base["policy_sha256"] = canonical_json_sha(base)
    return base


def write_search_policy(asset: str, payout: float = PAYOUT) -> Dict[str, Any]:
    payload = search_policy_document(asset, payout=payout)
    path = search_policy_path(asset)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return payload


def load_search_policy(asset: str = "XAUUSD_op") -> Dict[str, Any]:
    path = Path(asset) if isinstance(asset, Path) or str(asset).endswith(".json") else search_policy_path(str(asset))
    if not path.is_file():
        raise ValueError(f"missing manual search policy: {path}")
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("manual search policy must be a JSON object")
    return payload


def lane_schedule(asset: str) -> TradingSchedule:
    settings_path = ROOT / "settings.json"
    payload = json.loads(settings_path.read_text(encoding="utf-8"))
    lane = next(
        (item for item in payload.get("lanes") or () if str(item.get("symbol")) == str(asset)),
        None,
    )
    if lane is None or not isinstance(lane.get("schedule"), Mapping):
        raise ValueError(f"settings.json lane {asset!r} has no market schedule")
    return TradingSchedule.from_mapping(lane["schedule"])


def _read_coverage_timestamps(
    source: Mapping[str, Any], dates: Sequence[str]
) -> Tuple[List[float], List[str], List[str]]:
    """Read tick timestamps for one split coverage source."""
    import pandas as pd

    allowed_days = {
        int(
            pd.Timestamp(day, tz="UTC").timestamp() // 86400
        )
        for day in dates
    }
    timestamps: List[float] = []
    files_used: List[str] = []
    files_missing: List[str] = []
    kind = str(source.get("source") or "")
    if kind == "synthetic_tick_file":
        raw_path = str(source.get("path") or "")
        path = Path(raw_path)
        if not path.is_absolute():
            path = ROOT / path
        if not path.is_file():
            files_missing.append(str(path))
            return timestamps, files_used, files_missing
        files_used.append(str(path))
        frame = pd.read_csv(path, usecols=["received_at_ms"])
        values = frame["received_at_ms"].astype("float64").to_numpy() / 1000.0
        timestamps.extend(
            float(value)
            for value in values
            if int(float(value) // 86400) in allowed_days
        )
        return timestamps, files_used, files_missing
    if kind == "tick_store":
        raw_root = str(source.get("root") or "")
        root = Path(raw_root)
        if not root.is_absolute():
            root = ROOT / root
        for day in dates:
            path = root / f"{day}.csv"
            if not path.is_file():
                files_missing.append(str(path))
                continue
            files_used.append(str(path))
            frame = pd.read_csv(path, usecols=["received_at_ms"])
            values = frame["received_at_ms"].astype("float64").to_numpy() / 1000.0
            timestamps.extend(
                float(value)
                for value in values
                if int(float(value) // 86400) in allowed_days
            )
        return timestamps, files_used, files_missing
    raise ValueError(f"unsupported active-hour coverage source: {kind!r}")


_COVERAGE_BREAKDOWN_CACHE: Dict[Tuple[str, str, str], Dict[str, Any]] = {}


def active_hour_breakdown(
    asset: str,
    split: str,
    policy: Mapping[str, Any],
) -> Dict[str, Any]:
    """Compute schedule-aware active hours for one asset split.

    The coverage source is configured in the asset policy: existing
    discovery/holdout splits use their source synthetic tick corpus, while live
    validation uses the asset live tick store.  An hour counts only when the
    lane schedule is open for some part of that UTC hour and at least one tick
    falls in the hour.
    """
    splits = policy.get("splits") or {}
    dates = [str(day) for day in (splits.get(split) or ())]
    if not dates:
        raise ValueError(f"search policy has no dates for split {split!r}")
    coverage = ((policy.get("active_hour") or {}).get("coverage") or {}).get(split)
    if not isinstance(coverage, Mapping):
        raise ValueError(f"search policy has no active-hour coverage for split {split!r}")
    cache_key = (
        str(asset),
        str(split),
        tuple(str(day) for day in dates),
        canonical_json_sha(coverage),
    )
    cached = _COVERAGE_BREAKDOWN_CACHE.get(cache_key)
    if cached is not None:
        return dict(cached)
    schedule = lane_schedule(asset)
    timestamps, files_used, files_missing = _read_coverage_timestamps(coverage, dates)
    raw_buckets = sorted({int(ts // 3600) for ts in timestamps})
    active_buckets: List[int] = []
    closed_buckets = 0
    for bucket in raw_buckets:
        if schedule.is_open_between(bucket * 3600, (bucket + 1) * 3600):
            active_buckets.append(bucket)
        else:
            closed_buckets += 1
    present_days = {
        datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
        for ts in timestamps
    }
    missing_dates = [day for day in dates if day not in present_days]
    breakdown = {
        "split": split,
        "asset": str(asset),
        "coverage_source": str(coverage.get("source")),
        "coverage": dict(coverage),
        "files_used": files_used,
        "files_missing": files_missing,
        "missing_dates": missing_dates,
        "tick_count": len(timestamps),
        "raw_hour_buckets": len(raw_buckets),
        "schedule_closed_hours_excluded": closed_buckets,
        "active_hours": float(len(active_buckets)),
        "schedule": schedule.describe(),
        "start_hour": min(active_buckets) if active_buckets else None,
        "end_hour": max(active_buckets) if active_buckets else None,
    }
    _COVERAGE_BREAKDOWN_CACHE[cache_key] = dict(breakdown)
    return breakdown


def active_hours_for_split(
    asset: str,
    split: str,
    policy: Mapping[str, Any],
) -> float:
    return float(active_hour_breakdown(asset, split, policy)["active_hours"])


def all_event_families() -> List[str]:
    from engines.signal.event_driven.feature_schema import EVENT_TYPES, READINGS_BY_EVENT

    families: List[str] = []
    for event_id in sorted(EVENT_TYPES):
        for reading in READINGS_BY_EVENT[event_id]:
            families.append(f"{event_id}:{reading}")
    return families


def load_v2_bundle_policy():
    return load_bundle("v2"), load_matcher_policy()


def _match_row(
    row: Mapping[str, Any],
    *,
    playbooks: Sequence[Mapping[str, Any]],
    playbook_payload: Mapping[str, Any],
    policy_vetoes: Sequence[Mapping[str, Any]],
) -> Optional[Mapping[str, Any]]:
    global_vetoes = list(playbook_payload.get("global_vetoes") or [])
    primary, _matched_ids = select_candidate_playbook(row, playbooks)
    if primary is None:
        return None
    global_hits, playbook_hits, policy_hits = evaluate_candidate_vetoes(
        row,
        primary,
        global_vetoes=global_vetoes,
        policy_vetoes=policy_vetoes,
    )
    if global_hits or playbook_hits or policy_hits:
        return None
    return primary


def prepare_v2_rows(
    rows: Iterable[Mapping[str, Any]],
    *,
    bundle: Any = None,
    policy: Any = None,
) -> List[Dict[str, Any]]:
    """Match and score rows on the neutral v2 playbook/scorecard."""
    if bundle is None or policy is None:
        bundle, policy = load_v2_bundle_policy()
    playbooks = sorted(
        list(bundle.playbook.get("playbooks") or []),
        key=lambda item: (int(item.get("priority", 999) or 999), str(item.get("id") or "")),
    )
    policy_vetoes = list(policy.payload.get("vetoes") or [])
    prepared: List[Dict[str, Any]] = []
    for raw in rows:
        row = dict(raw)
        playbook = _match_row(
            row,
            playbooks=playbooks,
            playbook_payload=bundle.playbook,
            policy_vetoes=policy_vetoes,
        )
        if playbook is None:
            continue
        axes = score_axes_v2(row, bundle.scorecard)
        row["_v2_playbook_id"] = str(playbook.get("id"))
        row["_v2_total_score"] = int(axes["total_score"])
        row["_v2_total_max"] = int(axes["total_max"])
        row["_v2_outcome_code"] = (
            1
            if row.get("outcome") == "win"
            else 0
            if row.get("outcome") == "loss"
            else 2
            if row.get("outcome") == "draw"
            else -1
        )
        row["_v2_day"] = str(row.get("day") or "")
        row["_v2_timestamp"] = float(row.get("timestamp") or 0.0)
        prepared.append(row)
    return prepared


def active_hours(rows: Sequence[Mapping[str, Any]]) -> float:
    """Active market hours: distinct UTC hour buckets with a tick/candidate."""
    buckets = {
        int(float(row.get("timestamp") or 0.0) // 3600.0)
        for row in rows
        if row.get("timestamp") is not None
    }
    return float(len(buckets))


def _effective(total: int, offset: int, total_max: int) -> int:
    return max(0, min(int(total_max), int(total) + int(offset)))


def _pava_probabilities(
    counts: Mapping[int, Tuple[float, float]],
    *,
    total_max: int,
    prior_mean: float,
    prior_strength: float,
) -> Dict[str, float]:
    blocks: List[Dict[str, float]] = []
    for score in range(total_max + 1):
        wins, losses = counts.get(score, (0.0, 0.0))
        n = wins + losses
        block = {
            "start": float(score),
            "end": float(score),
            "sum": wins + prior_mean * prior_strength,
            "weight": n + prior_strength,
        }
        blocks.append(block)
        while len(blocks) >= 2:
            left, right = blocks[-2], blocks[-1]
            if left["sum"] / left["weight"] <= right["sum"] / right["weight"] + 1e-12:
                break
            blocks[-2:] = [
                {
                    "start": left["start"],
                    "end": right["end"],
                    "sum": left["sum"] + right["sum"],
                    "weight": left["weight"] + right["weight"],
                }
            ]
    table: Dict[str, float] = {}
    for block in blocks:
        value = block["sum"] / block["weight"]
        for score in range(int(block["start"]), int(block["end"]) + 1):
            table[str(score)] = round(float(value), 6)
    return table


def fit_table(
    rows: Sequence[Mapping[str, Any]],
    *,
    offsets: Mapping[str, int],
    total_max: int = 15,
    prior_strength: float = TABLE_PRIOR_STRENGTH,
) -> Tuple[Dict[str, float], Dict[str, Any]]:
    counts: Dict[int, Tuple[float, float]] = defaultdict(lambda: (0.0, 0.0))
    wins_total = losses_total = 0
    for row in rows:
        code = int(row.get("_v2_outcome_code", -1))
        if code not in (0, 1):
            continue
        total = int(row.get("_v2_total_score", 0))
        offset = int(offsets.get(str(row.get("_v2_playbook_id") or ""), 0) or 0)
        effective = _effective(total, offset, total_max)
        wins, losses = counts[effective]
        if code == 1:
            wins += 1
            wins_total += 1
        else:
            losses += 1
            losses_total += 1
        counts[effective] = (wins, losses)
    decided = wins_total + losses_total
    prior_mean = (wins_total / decided) if decided else 0.5
    table = _pava_probabilities(
        counts,
        total_max=total_max,
        prior_mean=prior_mean,
        prior_strength=prior_strength,
    )
    return table, {
        "n": decided,
        "wins": wins_total,
        "losses": losses_total,
        "prior_mean": round(prior_mean, 6),
        "prior_strength": float(prior_strength),
        "scores": {
            str(score): {
                "wins": int(counts.get(score, (0.0, 0.0))[0]),
                "losses": int(counts.get(score, (0.0, 0.0))[1]),
                "probability": table[str(score)],
            }
            for score in range(total_max + 1)
        },
    }


def _family_rows(
    rows: Sequence[Mapping[str, Any]], playbook_id: str
) -> List[Mapping[str, Any]]:
    return [
        row
        for row in rows
        if str(row.get("_v2_playbook_id") or "") == playbook_id
        and int(row.get("_v2_outcome_code", -1)) in (0, 1)
    ]


def _select_family_offsets(
    training: Sequence[Mapping[str, Any]],
    *,
    days: Sequence[str],
    playbook_ids: Sequence[str],
    total_max: int = 15,
    prior_strength: float = TABLE_PRIOR_STRENGTH,
    min_support: int = FAMILY_OFFSET_MIN_SUPPORT,
    min_days: int = FAMILY_OFFSET_MIN_DAYS,
    min_gain: float = FAMILY_OFFSET_MIN_BRIER_GAIN,
) -> Tuple[Dict[str, int], Dict[str, Any]]:
    """Choose profile-local integer family offsets by inner day-blocked OOF Brier."""
    day_list = [str(day) for day in days]
    base_fold_tables: Dict[str, Dict[str, float]] = {}
    for held in day_list:
        train_rows = [
            row for row in training if str(row.get("_v2_day") or "") != held
        ]
        table, _ = fit_table(
            train_rows,
            offsets={},
            total_max=total_max,
            prior_strength=prior_strength,
        )
        base_fold_tables[held] = table
    offsets: Dict[str, int] = {playbook_id: 0 for playbook_id in playbook_ids}
    meta: Dict[str, Any] = {}
    required_days = min(int(min_days), len(day_list))
    for playbook_id in playbook_ids:
        rows = _family_rows(training, playbook_id)
        row_days = {str(row.get("_v2_day") or "") for row in rows}
        support_ok = len(rows) >= int(min_support) and len(row_days) >= required_days
        entry: Dict[str, Any] = {
            "n": len(rows),
            "days": len(row_days),
            "support_required": int(min_support),
            "min_days_required": required_days,
            "supported": bool(support_ok),
            "selected": 0,
            "brier_by_offset": {},
            "min_brier_gain": float(min_gain),
        }
        if not support_ok:
            meta[playbook_id] = entry
            continue
        brier_by_offset: Dict[str, float] = {}
        for offset in OFFSET_RANGE:
            errors: List[float] = []
            for row in rows:
                day = str(row.get("_v2_day") or "")
                table = base_fold_tables.get(day)
                if table is None:
                    continue
                effective = _effective(
                    int(row.get("_v2_total_score", 0)), int(offset), total_max
                )
                p = float(table[str(effective)])
                y = 1.0 if int(row.get("_v2_outcome_code", 0)) == 1 else 0.0
                errors.append((p - y) ** 2)
            if errors:
                brier_by_offset[str(offset)] = round(sum(errors) / len(errors), 8)
        zero_brier = brier_by_offset.get("0")
        supported_offsets = sorted(
            ((offset, value) for offset, value in (
                (int(key), val) for key, val in brier_by_offset.items()
            )),
            key=lambda item: (item[1], abs(item[0]), item[0]),
        )
        selected = 0
        if supported_offsets:
            best_offset, best_brier = supported_offsets[0]
            if (
                best_offset != 0
                and zero_brier is not None
                and zero_brier - best_brier >= float(min_gain)
            ):
                selected = int(best_offset)
        entry["selected"] = int(selected)
        entry["brier_by_offset"] = brier_by_offset
        offsets[playbook_id] = int(selected)
        meta[playbook_id] = entry
    return offsets, meta


def _lookup(table: Mapping[str, Any], effective: int) -> float:
    value = table.get(str(int(effective)))
    if value is None:
        return 0.0
    return max(0.0, min(1.0, float(value)))


FAMILY_OFFSET_MODE_ZERO = "zero_baseline"
FAMILY_OFFSET_MODE_STABLE = "stable"
FAMILY_OFFSET_MODES = (FAMILY_OFFSET_MODE_ZERO, FAMILY_OFFSET_MODE_STABLE)
FAMILY_OFFSET_STABILITY_MIN_FOLDS = 3
FAMILY_OFFSET_STABLE_MIN_BRIER_GAIN = 0.002
AUDIT_MIN_HIGH_TAIL_DECIDED = 30
AUDIT_MIN_HIGH_TAIL_DAYS = 2


def _stable_family_offsets(
    rows: Sequence[Mapping[str, Any]],
    *,
    days: Sequence[str],
    playbook_ids: Sequence[str],
    total_max: int,
    prior_strength: float,
    min_gain: float,
    min_folds: int,
) -> Tuple[Dict[str, int], Dict[str, Any], Dict[str, Dict[str, int]]]:
    """Select only cross-fold stable integer family offsets.

    Offsets are observed independently in each outer day-blocked fold, but a
    nonzero value is accepted only when it appears in at least ``min_folds``
    folds, has the same sign in every nonzero fold, and the family has support
    on the required discovery days.  The accepted vector is then used unchanged
    by every fold table and by the final all-discovery table.
    """
    day_list = [str(day) for day in days]
    fold_selected: Dict[str, Dict[str, int]] = {}
    fold_meta: Dict[str, Dict[str, Any]] = {}
    for held in day_list:
        train = [
            row for row in rows if str(row.get("_v2_day") or "") != held
        ]
        train_days = [day for day in day_list if day != held]
        offsets, meta = _select_family_offsets(
            train,
            days=train_days,
            playbook_ids=playbook_ids,
            total_max=total_max,
            prior_strength=prior_strength,
            min_gain=min_gain,
        )
        fold_selected[held] = dict(offsets)
        fold_meta[held] = {
            "observed_offsets": dict(offsets),
            "offset_selection": {
                key: {
                    "n": value.get("n"),
                    "supported": value.get("supported"),
                    "selected": value.get("selected"),
                    "brier_by_offset": value.get("brier_by_offset"),
                }
                for key, value in meta.items()
            },
        }
    stable: Dict[str, int] = {}
    families_meta: Dict[str, Any] = {}
    required_days = min(FAMILY_OFFSET_MIN_DAYS, len(day_list))
    for playbook_id in playbook_ids:
        fam_rows = [
            row
            for row in rows
            if str(row.get("_v2_playbook_id") or "") == str(playbook_id)
            and int(row.get("_v2_outcome_code", -1)) in (0, 1)
        ]
        present_days = {
            str(row.get("_v2_day") or "") for row in fam_rows
        }
        supported = (
            len(fam_rows) >= FAMILY_OFFSET_MIN_SUPPORT
            and len(present_days) >= required_days
        )
        values = [
            int((fold_selected.get(day) or {}).get(playbook_id, 0))
            for day in day_list
        ]
        nonzero_values = [value for value in values if value != 0]
        counts = Counter(values)
        mode_value, mode_count = counts.most_common(1)[0] if counts else (0, 0)
        same_sign = all(
            value == 0 or int(value) * int(mode_value) > 0
            for value in values
        )
        stable_value = 0
        if (
            supported
            and mode_value != 0
            and mode_count >= int(min_folds)
            and same_sign
        ):
            stable_value = int(mode_value)
        stable[str(playbook_id)] = stable_value
        families_meta[str(playbook_id)] = {
            "n": len(fam_rows),
            "days": len(present_days),
            "supported": bool(supported),
            "selected": int(stable_value),
            "fold_values": {
                day: int((fold_selected.get(day) or {}).get(playbook_id, 0))
                for day in day_list
            },
            "stable": bool(stable_value != 0),
            "stability_min_folds": int(min_folds),
            "min_brier_gain": float(min_gain),
        }
    return stable, families_meta, fold_meta


def fit_calibration(
    rows: Sequence[Mapping[str, Any]],
    *,
    asset: str,
    playbook_ids: Sequence[str],
    total_max: int = 12,
    prior_strength: float = TABLE_PRIOR_STRENGTH,
    offsets_mode: str = FAMILY_OFFSET_MODE_STABLE,
    offset_min_gain: float = FAMILY_OFFSET_STABLE_MIN_BRIER_GAIN,
    offset_stability_min_folds: int = FAMILY_OFFSET_STABILITY_MIN_FOLDS,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Fit asset-specific day-blocked OOF calibration and enrich rows.

    In ``stable`` mode family offsets are selected by day-blocked folds, accepted
    only when consistent across folds and discovery days, and then frozen for
    all OOF fold tables and the final all-discovery table.  ``zero_baseline``
    forces all offsets to zero for diagnostic comparison.
    """
    mode = str(offsets_mode)
    if mode not in FAMILY_OFFSET_MODES:
        raise ValueError(
            f"unsupported calibration offsets_mode: {offsets_mode!r}; "
            f"expected one of {FAMILY_OFFSET_MODES}"
        )
    days = sorted(
        {str(row.get("_v2_day") or "") for row in rows if row.get("_v2_day")}
    )
    if not days:
        raise ValueError("calibration requires discovery day labels")
    enriched = [dict(row) for row in rows]
    if mode == FAMILY_OFFSET_MODE_ZERO:
        stable_offsets = {str(playbook_id): 0 for playbook_id in playbook_ids}
        family_meta = {
            str(playbook_id): {
                "n": 0,
                "days": 0,
                "supported": False,
                "selected": 0,
                "fold_values": {day: 0 for day in days},
                "stable": False,
                "stability_min_folds": int(offset_stability_min_folds),
                "min_brier_gain": float(offset_min_gain),
            }
            for playbook_id in playbook_ids
        }
        fold_selected_meta: Dict[str, Any] = {
            held: {
                "observed_offsets": dict(stable_offsets),
                "offset_selection": {"mode": FAMILY_OFFSET_MODE_ZERO, "stable": True},
            }
            for held in days
        }
    else:
        stable_offsets, family_meta, fold_selected_meta = _stable_family_offsets(
            enriched,
            days=days,
            playbook_ids=playbook_ids,
            total_max=total_max,
            prior_strength=prior_strength,
            min_gain=float(offset_min_gain),
            min_folds=int(offset_stability_min_folds),
        )
    # Fit fold tables with the frozen stable offsets, then predict held day.
    fold_meta: Dict[str, Any] = {}
    for held in days:
        train = [
            row for row in enriched if str(row.get("_v2_day") or "") != held
        ]
        fold_table, fold_table_meta = fit_table(
            train,
            offsets=stable_offsets,
            total_max=total_max,
            prior_strength=prior_strength,
        )
        fold_meta[held] = {
            **fold_selected_meta.get(held, {}),
            "offsets": dict(stable_offsets),
            "table_fit": {
                "n": fold_table_meta.get("n"),
                "wins": fold_table_meta.get("wins"),
                "prior_mean": fold_table_meta.get("prior_mean"),
                "scores": fold_table_meta.get("scores"),
            },
        }
        for idx, row in enumerate(enriched):
            if str(row.get("_v2_day") or "") != held:
                continue
            playbook_id = str(row.get("_v2_playbook_id") or "")
            offset = int(stable_offsets.get(playbook_id, 0) or 0)
            effective = _effective(
                int(row.get("_v2_total_score", 0)), offset, total_max
            )
            probability = _lookup(fold_table, effective)
            row["_v2_oof_probability"] = round(probability, 6)
            row["_v2_oof_effective_score"] = int(effective)
    final_offsets = dict(stable_offsets)
    final_table, final_table_meta = fit_table(
        enriched,
        offsets=final_offsets,
        total_max=total_max,
        prior_strength=prior_strength,
    )
    errors: List[float] = []
    logloss_terms: List[float] = []
    wins = 0
    n_oof = 0
    for idx, row in enumerate(enriched):
        code = int(row.get("_v2_outcome_code", -1))
        if code not in (0, 1):
            continue
        p = float(row.get("_v2_oof_probability") or 0.5)
        y = 1.0 if code == 1 else 0.0
        errors.append((p - y) ** 2)
        logloss_terms.append(
            -(y * math.log(max(p, 1e-9)) + (1.0 - y) * math.log(max(1.0 - p, 1e-9)))
        )
        wins += int(code == 1)
        n_oof += 1
    oof_metrics = {
        "days": days,
        "n": n_oof,
        "wins": wins,
        "win_rate": round(wins / n_oof, 6) if n_oof else None,
        "brier": round(sum(errors) / len(errors), 6) if errors else None,
        "logloss": (
            round(sum(logloss_terms) / len(logloss_terms), 6)
            if logloss_terms
            else None
        ),
    }
    calibration: Dict[str, Any] = {
        "method": PROFILE_CALIBRATION_METHOD,
        "fitted_on_split": "discovery",
        "fitted_on_asset": str(asset),
        "prior_strength": float(prior_strength),
        "prior_mean": float(final_table_meta.get("prior_mean") or 0.5),
        "probabilities_by_total": final_table,
        "family_offsets": dict(sorted(final_offsets.items())),
        "support": {
            "family_offset_mode": mode,
            "family_offset_stable": True,
            "family_offset_min_support": FAMILY_OFFSET_MIN_SUPPORT,
            "family_offset_min_days": FAMILY_OFFSET_MIN_DAYS,
            "family_offset_min_brier_gain": float(offset_min_gain),
            "family_offset_stability_min_folds": int(offset_stability_min_folds),
            "families": family_meta,
        },
        "day_blocked_oof": {
            **oof_metrics,
            "folds": fold_meta,
            "final_table_fit": {
                "n": final_table_meta.get("n"),
                "wins": final_table_meta.get("wins"),
                "prior_mean": final_table_meta.get("prior_mean"),
                "scores": final_table_meta.get("scores"),
            },
        },
        "derivation": {
            "source_split": "discovery",
            "source_days": days,
            "method": (
                "day_blocked_oof_beta_binomial_pava_stable_family_offsets"
                if mode == FAMILY_OFFSET_MODE_STABLE
                else "day_blocked_oof_beta_binomial_pava_zero_offsets"
            ),
            "offsets_mode": mode,
            "offset_min_gain": float(offset_min_gain),
            "offset_stability_min_folds": int(offset_stability_min_folds),
            "prior_strength": float(prior_strength),
        },
        "payout_rate": PAYOUT,
        "breakeven": BREAKEVEN,
    }
    calibration["calibration_id"] = (
        f"{asset}-{PROFILE_CALIBRATION_METHOD}-"
        + hashlib.sha256(
            json.dumps(
                {
                    "probabilities_by_total": final_table,
                    "family_offsets": final_offsets,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()[:12]
    )
    normalized = validate_profile_calibration(calibration)
    normalized["calibration_sha256"] = canonical_json_sha(normalized)
    return normalized, enriched


def calibration_audit(
    calibration: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    *,
    breakeven: float = BREAKEVEN,
    min_high_tail_decided: int = AUDIT_MIN_HIGH_TAIL_DECIDED,
    min_high_tail_days: int = AUDIT_MIN_HIGH_TAIL_DAYS,
) -> Dict[str, Any]:
    """Audit deployable calibration + realized high-tail OOF support."""
    table = calibration.get("probabilities_by_total") or {}
    table_values = [float(value) for value in table.values()]
    final_max = max(table_values) if table_values else None
    high_table_scores = [
        score
        for score, value in table.items()
        if float(value) >= float(breakeven)
    ]
    final_clears = bool(final_max is not None and final_max >= float(breakeven))
    high_rows: List[Mapping[str, Any]] = []
    high_days: Dict[str, int] = defaultdict(int)
    day_stats: Dict[str, Dict[str, Any]] = {}
    day_groups: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        if int(row.get("_v2_outcome_code", -1)) not in (0, 1):
            continue
        day = str(row.get("_v2_day") or "unknown")
        day_groups[day].append(row)
        probability = float(row.get("_v2_oof_probability") or 0.0)
        if probability >= float(breakeven):
            high_rows.append(row)
            high_days[day] += 1
    high_decided = len(high_rows)
    high_wins = sum(1 for row in high_rows if int(row.get("_v2_outcome_code", 0)) == 1)
    high_losses = high_decided - high_wins
    high_win_rate = high_wins / high_decided if high_decided else None
    high_pred_mean = (
        sum(float(row.get("_v2_oof_probability") or 0.0) for row in high_rows)
        / high_decided
        if high_decided
        else None
    )
    high_low, high_high = _wilson(high_wins, high_decided)
    for day, group in day_groups.items():
        wins = sum(1 for row in group if int(row.get("_v2_outcome_code", 0)) == 1)
        mean_p = sum(float(row.get("_v2_oof_probability") or 0.0) for row in group) / len(group)
        day_stats[day] = {
            "decided": len(group),
            "wins": wins,
            "actual_win_rate": round(wins / len(group), 6) if group else None,
            "mean_predicted": round(mean_p, 6),
            "high_tail_rows": int(high_days.get(day, 0)),
        }
    support_days = sum(1 for day, count in high_days.items() if count > 0)
    tail_supported = bool(
        high_decided >= int(min_high_tail_decided)
        and support_days >= int(min_high_tail_days)
    )
    tail_realized_clears = bool(
        high_win_rate is not None and high_win_rate >= float(breakeven)
    )
    offsets = calibration.get("family_offsets") or {}
    nonzero_offsets = {
        str(key): int(value)
        for key, value in offsets.items()
        if int(value or 0) != 0
    }
    support_meta = calibration.get("support") or {}
    offsets_stable = bool(
        not nonzero_offsets
        or support_meta.get("family_offset_stable", False)
    )
    failures: List[str] = []
    if not final_clears:
        failures.append(
            f"final calibration table max {final_max} is below break-even {breakeven}"
        )
    if not offsets_stable:
        failures.append("family offsets are not stable across discovery folds")
    if not tail_supported:
        failures.append(
            f"OOF high-tail support too thin: decided={high_decided}, "
            f"days={support_days} (need {min_high_tail_decided} rows across "
            f"{min_high_tail_days} days)"
        )
    if high_decided and not tail_realized_clears:
        failures.append(
            f"OOF high-tail realized win rate {high_win_rate} is below "
            f"break-even {breakeven}"
        )
    return {
        "breakeven": float(breakeven),
        "final_table_max_probability": final_max,
        "final_table_clears_breakeven": final_clears,
        "final_table_scores_at_or_above_breakeven": high_table_scores,
        "family_offsets": dict(offsets),
        "nonzero_family_offsets": nonzero_offsets,
        "offsets_stable": offsets_stable,
        "oof_high_tail_predicted_rows": high_decided,
        "oof_high_tail_wins": high_wins,
        "oof_high_tail_losses": high_losses,
        "oof_high_tail_predicted_mean": (
            None if high_pred_mean is None else round(high_pred_mean, 6)
        ),
        "oof_high_tail_realized_win_rate": (
            None if high_win_rate is None else round(high_win_rate, 6)
        ),
        "oof_high_tail_wilson_low": (
            None if high_low is None else round(float(high_low), 6)
        ),
        "oof_high_tail_wilson_high": (
            None if high_high is None else round(float(high_high), 6)
        ),
        "oof_high_tail_support_days": support_days,
        "oof_high_tail_support_by_day": dict(sorted(high_days.items())),
        "oof_high_tail_supported": tail_supported,
        "oof_high_tail_realized_clears_breakeven": tail_realized_clears,
        "min_high_tail_decided": int(min_high_tail_decided),
        "min_high_tail_days": int(min_high_tail_days),
        "by_day": dict(sorted(day_stats.items())),
        "ready_for_search": not failures,
        "failures": failures,
    }


def profile_probability(
    row: Mapping[str, Any],
    calibration: Mapping[str, Any],
    *,
    use_oof: bool = False,
    scorecard: Optional[Mapping[str, Any]] = None,
) -> Tuple[Optional[float], int]:
    if use_oof:
        return (
            _round(row.get("_v2_oof_probability")),
            int(row.get("_v2_oof_effective_score", row.get("_v2_total_score", 0))),
        )
    if scorecard is None:
        scorecard = _default_scorecard()
    probability, effective, _offset = profile_probability_from_total(
        int(row.get("_v2_total_score", 0)),
        int(row.get("_v2_total_max", 15) or 15),
        str(row.get("_v2_playbook_id") or ""),
        calibration,
        scorecard,
    )
    return probability, effective


_DEFAULT_SCORECARD: Optional[Mapping[str, Any]] = None
_DEFAULT_PLAYBOOKS: Optional[list[Mapping[str, Any]]] = None


def _default_scorecard() -> Mapping[str, Any]:
    global _DEFAULT_SCORECARD, _DEFAULT_PLAYBOOKS
    if _DEFAULT_SCORECARD is None or _DEFAULT_PLAYBOOKS is None:
        bundle, _policy = load_v2_bundle_policy()
        _DEFAULT_SCORECARD = bundle.scorecard
        _DEFAULT_PLAYBOOKS = list(bundle.playbook.get("playbooks") or [])
    return _DEFAULT_SCORECARD


def _default_playbook_map() -> Dict[str, Mapping[str, Any]]:
    _default_scorecard()
    return {
        str(playbook.get("id")): playbook
        for playbook in (_DEFAULT_PLAYBOOKS or ())
    }


def condition_metrics(
    rows: Sequence[Mapping[str, Any]], payout: float = PAYOUT
) -> Dict[str, Dict[str, Any]]:
    grouped: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        if row.get("outcome") not in ("win", "loss"):
            continue
        for key in condition_candidate_keys(condition_facts(row)):
            grouped[key].append(row)
    metrics: Dict[str, Dict[str, Any]] = {}
    for key, subset in grouped.items():
        if len(subset) < 150:
            continue
        ordered = sorted(
            subset,
            key=lambda row: (
                float(row.get("timestamp") or 0.0),
                str(row.get("_v2_playbook_id") or ""),
            ),
        )
        wins = sum(1 for row in ordered if row.get("outcome") == "win")
        losses = len(ordered) - wins
        pnl = 0.0
        peak = 0.0
        max_dd = 0.0
        streak = 0
        max_streak = 0
        for row in ordered:
            if row.get("outcome") == "win":
                pnl += payout
                streak = 0
            else:
                pnl -= 1.0
                streak += 1
                max_streak = max(max_streak, streak)
            peak = max(peak, pnl)
            max_dd = min(max_dd, pnl - peak)
        win_rate = wins / len(ordered)
        low, high = _wilson(wins, len(ordered))
        metrics[key] = {
            "n": len(ordered),
            "wins": wins,
            "losses": losses,
            "win_rate": round(win_rate, 6),
            "ev": round(win_rate * payout - (1.0 - win_rate), 6),
            "wilson_low": None if low is None else round(low, 6),
            "wilson_high": None if high is None else round(high, 6),
            "observed_max_drawdown_usd": round(abs(max_dd), 6),
            "observed_max_losing_streak": int(max_streak),
        }
    return metrics


def condition_action_codes(
    rows: Sequence[Mapping[str, Any]], actions: Mapping[str, str]
) -> List[int]:
    codes: List[int] = []
    for row in rows:
        code = 2
        for key in condition_candidate_keys(condition_facts(row)):
            action = actions.get(key)
            if action == "wait":
                code = 0
                break
            if action == "cautious":
                code = 1
                break
        codes.append(code)
    return codes


def condition_policy_v2(
    metrics: Mapping[str, Mapping[str, Any]],
    actions: Mapping[str, str],
    *,
    pmin: float,
    payout: float,
    dd_budget: float,
    streak_budget: int,
    allow_threshold: Optional[float] = None,
    cautious_threshold: Optional[float] = None,
) -> Dict[str, Any]:
    breakeven = 1.0 / (1.0 + payout)
    cautious_probability = min(0.99, max(breakeven + 0.005, float(pmin) + 0.005))
    conditions: Dict[str, Any] = {}
    for key, metric in sorted(metrics.items()):
        action = str(actions.get(key) or "wait")
        policy: Dict[str, Any] = {
            "action": action,
            "allow_martingale": False,
            "cooldown_multiplier": 2.0 if action == "cautious" else 1.0,
            "derivation": dict(metric),
        }
        if action in ("allow", "cautious"):
            policy["max_drawdown_usd"] = round(
                max(2.0, min(float(dd_budget), float(math.ceil(float(metric["observed_max_drawdown_usd"]))))),
                6,
            )
            policy["max_losing_streak"] = int(
                max(2, min(int(streak_budget), int(metric["observed_max_losing_streak"])))
            )
            if action == "cautious":
                policy["min_probability"] = round(cautious_probability, 6)
        conditions[key] = policy
    return {
        "schema_version": "1.0.0",
        "taxonomy": {
            "levels": [
                ["volatility.state"],
                ["volatility.state", "auction_state.label"],
                ["volatility.state", "auction_state.label", "walk_relation"],
            ],
            "fallback": "deepest_supported_parent",
        },
        "default": {
            "action": "allow",
            "max_drawdown_usd": round(float(dd_budget), 6),
            "max_losing_streak": int(streak_budget),
            "allow_martingale": False,
        },
        "conditions": conditions,
        "state_rules": {
            "breach_action": "wait",
            "reset": ["condition_change", "utc_day_rollover"],
            "shadow_recovery": {
                "prior_alpha": 1.0,
                "prior_beta": 1.0,
                "confidence": 0.8,
                "min_shadow_trades": 8,
                "breakeven": round(breakeven, 6),
            },
        },
        "risk_budget": {
            "max_drawdown_usd": float(dd_budget),
            "max_losing_streak": int(streak_budget),
            "shadow_confidence": 0.8,
            "min_shadow_trades": 8,
            "min_discovery_support": 150,
        },
        "derivation": {
            "source_split": "discovery",
            "source_provenance": "synthetic_5s",
            "payout": payout,
            "breakeven": round(breakeven, 6),
            "allow_threshold": allow_threshold,
            "cautious_threshold": cautious_threshold,
            "condition_metrics": dict(metrics),
        },
    }


def bands_from_floor(pmin: float = BREAKEVEN) -> List[Dict[str, Any]]:
    """Canonical 8-band table with edge_low_1 at/above break-even."""
    floor = max(float(BREAKEVEN), float(pmin))
    thresholds = [0.0]
    for base in GLOBAL_ACTION_FLOORS:
        thresholds.append(max(float(base), floor))
    # Enforce strictly increasing thresholds; if a raised floor collides,
    # shift subsequent thresholds upward by a small deterministic step.
    for index in range(2, len(thresholds)):
        if thresholds[index] <= thresholds[index - 1]:
            thresholds[index] = min(1.0, thresholds[index - 1] + 0.001)
    # If still not strictly increasing at 1.0, spread from floor to 1.0.
    if any(thresholds[i] <= thresholds[i - 1] for i in range(1, len(thresholds))):
        span = max(0.000001, 1.0 - floor)
        thresholds = [0.0] + [
            round(floor + span * (i - 1) / 6.0, 6) for i in range(1, 7)
        ]
    bands = []
    for index, (band_id, admission, cap) in enumerate(CANONICAL_BAND_SPECS):
        bands.append(
            {
                "id": band_id,
                "min_probability": round(float(thresholds[index]), 6),
                "admission": admission,
                "cap": float(cap),
            }
        )
    return validate_profile_band_table(bands)


def band_derivation_v2(
    pmin: float,
    *,
    payout: float = PAYOUT,
    extra: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    payload = {
        "basis": "canonical_break_even_anchored_8_band_profile_ladder",
        "payout": payout,
        "breakeven": round(1.0 / (1.0 + payout), 6),
        "profile_admission_floor": round(float(pmin), 6),
        "experimental_below_breakeven": False,
        "source_split": "discovery",
        "source_provenance": "synthetic_5s",
    }
    if extra:
        payload.update(dict(extra))
    return payload


def simulate_v2(
    rows: Sequence[Mapping[str, Any]],
    *,
    calibration: Mapping[str, Any],
    bands: Sequence[Mapping[str, Any]],
    gate: Mapping[str, Any],
    cooldown_seconds: float,
    condition_risk: Mapping[str, Any],
    allowed_families: Sequence[str] = (),
    payout: float = PAYOUT,
    use_oof: bool = False,
    hours: Optional[float] = None,
    scorecard: Optional[Mapping[str, Any]] = None,
    playbooks: Sequence[Mapping[str, Any]] = (),
) -> Dict[str, Any]:
    """Sequential one-open-trade simulation matching runtime v2 admission."""
    normalized_calibration = validate_profile_calibration(calibration)
    normalized_bands = validate_profile_band_table(bands)
    if scorecard is None:
        scorecard = _default_scorecard()
    playbook_map = {
        str(pb.get("id")): pb for pb in playbooks
    } if playbooks else _default_playbook_map()
    allowed = set(str(item) for item in allowed_families) if allowed_families else None
    condition_risk = dict(condition_risk or {})
    ordered = sorted(
        rows,
        key=lambda row: (
            float(row.get("timestamp") or 0.0),
            str(row.get("_v2_playbook_id") or ""),
            str(row.get("reading") or ""),
            str(row.get("direction") or ""),
        ),
    )
    state = new_condition_state()
    pending_shadow: deque = deque()
    pending_realized: deque = deque()
    last_entry: Optional[float] = None
    last_key: Dict[Tuple[int, str], float] = {}
    placed: List[Dict[str, Any]] = []
    condition_stats: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {"candidates": 0, "policy_wait": 0, "cautious": 0, "waiting": 0}
    )
    last_day: Optional[str] = None

    def process_due(timestamp: float) -> None:
        while pending_shadow and float(pending_shadow[0]["expiry"]) <= timestamp:
            pending = pending_shadow.popleft()
            entry = condition_entry(state, pending["key"])
            record_shadow_outcome(entry, pending["outcome"])
        while pending_realized and float(pending_realized[0]["expiry"]) <= timestamp:
            pending = pending_realized.popleft()
            entry = condition_entry(state, pending["key"])
            record_realized_outcome(
                entry,
                pending["outcome"],
                pending["profit"],
                timestamp=timestamp,
                policy=pending["policy"],
            )

    for row in ordered:
        timestamp = float(row.get("timestamp") or 0.0)
        day = str(row.get("day") or "")
        if last_day is not None and day != last_day:
            roll_condition_day(state, timestamp)
        last_day = day
        process_due(timestamp)
        outcome = row.get("outcome")
        resolved = (
            resolve_condition(row, condition_risk)
            if condition_risk
            else {
                "key": "default",
                "facts": {},
                "action": "allow",
                "policy": {},
                "matched": False,
            }
        )
        condition_key = str(resolved.get("key") or "default")
        policy = (
            resolved.get("policy")
            if isinstance(resolved.get("policy"), Mapping)
            else {}
        )
        action = str(resolved.get("action") or "allow")
        entry = condition_entry(state, condition_key)
        waiting, wait_reason, _ = condition_wait_status(entry, resolved, condition_risk)
        condition_stats[condition_key]["candidates"] += 1
        if action == "cautious":
            condition_stats[condition_key]["cautious"] += 1
        if action == "wait":
            condition_stats[condition_key]["policy_wait"] += 1
        if waiting:
            condition_stats[condition_key]["waiting"] += 1
            if outcome in ("win", "loss"):
                pending_shadow.append(
                    {
                        "expiry": timestamp + 60.0,
                        "key": condition_key,
                        "outcome": outcome,
                    }
                )
            continue
        if allowed is not None:
            family = f"{int(row.get('event_id') or 0)}:{str(row.get('reading') or '')}"
            if family not in allowed:
                continue
        if not use_oof:
            playbook_doc = playbook_map.get(str(row.get("_v2_playbook_id") or ""))
            if playbook_doc is None:
                continue
            decision = evaluate_candidate(
                row,
                playbook_doc,
                scorecard,
                normalized_calibration,
                normalized_bands,
                payout=payout,
            )
            probability = decision.get("probability")
            effective = int(decision.get("effective_score", 0) or 0)
            band = decision.get("band") or {}
            admission = str(decision.get("admission") or "deny")
        else:
            probability, effective = profile_probability(
                row,
                normalized_calibration,
                use_oof=True,
                scorecard=scorecard,
            )
            if probability is None:
                continue
            band, admission, _cap = resolve_candidate_band(
                probability, normalized_bands
            )
        if probability is None or admission == "deny":
            continue
        if action == "cautious":
            expected_value = probability * (1.0 + payout) - 1.0
            if cautious_policy_failures(
                policy,
                probability=float(probability),
                score=float(effective),
                expected_value=float(expected_value),
            ):
                continue
        if _gate_failures(row, gate):
            continue
        if last_entry is not None and timestamp - last_entry < OPEN_TRADE_SECONDS:
            continue
        key = cooldown_key(row.get("event_id"), row.get("trigger_level"))
        effective_cooldown = float(cooldown_seconds)
        if action == "cautious":
            effective_cooldown *= max(
                0.0, float(policy.get("cooldown_multiplier", 1.0) or 1.0)
            )
        if cooldown_active(
            timestamp,
            last_key,
            event_id=row.get("event_id"),
            trigger_level=row.get("trigger_level"),
            cooldown_seconds=effective_cooldown,
        ):
            continue
        last_entry = timestamp
        last_key[key] = timestamp
        placed.append(
            {
                "asset": str(row.get("asset") or ""),
                "timestamp": timestamp,
                "day": day,
                "family": str(row.get("_v2_playbook_id") or ""),
                "event_id": int(row.get("event_id") or 0),
                "reading": str(row.get("reading") or ""),
                "direction": str(row.get("direction") or ""),
                "outcome": outcome,
                "score": float(effective),
                "probability": round(float(probability), 6),
                "band": str(band.get("id") or ""),
                "cap": float(band.get("cap") or 1.0),
                "condition_key": condition_key,
                "condition_action": action,
            }
        )
        if outcome in ("win", "loss", "draw"):
            profit = payout if outcome == "win" else -1.0 if outcome == "loss" else 0.0
            pending_realized.append(
                {
                    "expiry": timestamp + 60.0,
                    "key": condition_key,
                    "outcome": outcome,
                    "profit": profit,
                    "policy": policy,
                }
            )
    decided_rows = [
        trade for trade in placed if trade.get("outcome") in ("win", "loss")
    ]
    wins = sum(1 for trade in decided_rows if trade.get("outcome") == "win")
    losses = len(decided_rows) - wins
    draws = sum(1 for trade in placed if trade.get("outcome") == "draw")
    win_rate = wins / len(decided_rows) if decided_rows else None
    ev = (win_rate * payout - (1.0 - win_rate)) if win_rate is not None else None
    low, high = _wilson(wins, len(decided_rows))
    ev_lower = (float(low) * payout - (1.0 - float(low))) if low is not None else -9.0
    equity = peak = max_dd = 0.0
    streak = max_streak = 0
    for trade in decided_rows:
        if trade.get("outcome") == "win":
            equity += payout
            streak = 0
        else:
            equity -= 1.0
            streak += 1
            max_streak = max(max_streak, streak)
        peak = max(peak, equity)
        max_dd = min(max_dd, equity - peak)
    by_day: Dict[str, Dict[str, Any]] = {}
    by_family: Dict[str, Dict[str, Any]] = {}
    by_band: Dict[str, Dict[str, Any]] = {}
    for trade in decided_rows:
        for bucket, key in (
            (by_day, str(trade.get("day") or "unknown")),
            (by_family, str(trade.get("family") or "unknown")),
            (by_band, str(trade.get("band") or "unknown")),
        ):
            entry = bucket.setdefault(key, {"n": 0, "wins": 0})
            entry["n"] += 1
            if trade.get("outcome") == "win":
                entry["wins"] += 1

    def finish(bucket: Mapping[str, Mapping[str, int]]) -> Dict[str, Any]:
        return {
            key: {
                "n": entry["n"],
                "wins": entry["wins"],
                "win_rate": round(entry["wins"] / entry["n"], 6) if entry["n"] else None,
                "ev": (
                    round((entry["wins"] / entry["n"]) * payout - (1 - entry["wins"] / entry["n"]), 6)
                    if entry["n"]
                    else None
                ),
            }
            for key, entry in sorted(bucket.items())
        }

    active_hours_value = float(hours) if hours is not None else active_hours(rows)
    trades_per_hour = (
        round(len(placed) / active_hours_value, 4) if active_hours_value > 0 else 0.0
    )
    decided = len(decided_rows)
    return {
        "total_rows": len(rows),
        "trades": len(placed),
        "decided": decided,
        "wins": wins,
        "losses": losses,
        "draws": draws,
        "active_hours": round(active_hours_value, 4),
        "trades_per_hour": trades_per_hour,
        "win_rate": None if win_rate is None else round(win_rate, 6),
        "ev": None if ev is None else round(ev, 6),
        "wilson_low": None if low is None else round(float(low), 6),
        "wilson_high": None if high is None else round(float(high), 6),
        "ev_lower": round(ev_lower, 6),
        "net_at_1": round(equity, 6),
        "max_drawdown": round(max_dd, 6),
        "max_losing_streak": int(max_streak),
        "by_day": finish(by_day),
        "by_family": finish(by_family),
        "by_band": finish(by_band),
        "conditions": dict(sorted(condition_stats.items())),
        "trades_detail": placed,
    }


def make_profile_payload(
    *,
    asset: str,
    tier: str,
    calibration: Mapping[str, Any],
    bands: Sequence[Mapping[str, Any]],
    band_derivation: Mapping[str, Any],
    condition_risk: Mapping[str, Any],
    gate: Mapping[str, Any],
    cooldown_seconds: float,
    fit_metadata: Mapping[str, Any],
    allowed_families: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    return {
        "profile_id": tier,
        "mode": "manual",
        "payout_floor": PAYOUT,
        "expiry_seconds": 60,
        "signal_valid_for_seconds": 8,
        "min_delta_pips": 0.0,
        "signal_cooldown_seconds": float(cooldown_seconds),
        "reentry_chain": "none",
        "context_card": {"gate": dict(gate)},
        "allowed_families": (
            list(allowed_families)
            if allowed_families is not None
            else all_event_families()
        ),
        "calibration": dict(calibration),
        "probability_bands": [dict(band) for band in bands],
        "band_derivation": dict(band_derivation),
        "condition_risk": dict(condition_risk),
        "fit_metadata": {
            "asset": str(asset),
            "profile_id": tier,
            **dict(fit_metadata),
        },
    }


def profile_to_calibration(payload: Mapping[str, Any]):
    from engines.signal.event_driven.calibration import EventDrivenCalibration

    return EventDrivenCalibration.from_mapping(payload)
