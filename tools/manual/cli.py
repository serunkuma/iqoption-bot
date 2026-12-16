"""Offline manual walking of event-driven candidates and context cards.

Read-only: reads candidate ledgers, labels, trades, and settings; never opens
the bridge or places orders.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from engines.events.reason_codes import (
    DECISION_REASON_CODES,
    normalize_reason_codes,
)
from engines.signal.event_driven.context_card import (
    render_context_card_markdown,
    render_context_card_text,
)
from engines.storage.decisions import DecisionJournal
from settings import SettingsError, load_settings

ROOT = Path(__file__).resolve().parents[2]


def _read_jsonl(path: Path) -> List[dict]:
    if not path.is_file():
        return []
    rows: List[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _discover_runs(settings: Any, mode: Optional[str]) -> List[dict]:
    ledger_root = Path(settings.storage.ledger_root)
    if not ledger_root.is_dir():
        return []
    found: List[dict] = []
    modes = [mode] if mode else ["live", "demo", "paper"]
    for mode_name in modes:
        base = ledger_root / mode_name
        if not base.is_dir():
            continue
        for run_dir in base.iterdir():
            if not run_dir.is_dir():
                continue
            candidates_path = run_dir / "candidates.jsonl"
            if not candidates_path.is_file():
                continue
            run_id = run_dir.name
            run_json = Path(settings.storage.run_root) / run_id / "run.json"
            meta: Dict[str, Any] = {}
            if run_json.is_file():
                try:
                    meta = json.loads(run_json.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    meta = {}
            mtime = candidates_path.stat().st_mtime
            found.append(
                {
                    "run_id": run_id,
                    "mode": mode_name,
                    "dir": run_dir,
                    "meta": meta,
                    "mtime": mtime,
                }
            )
    found.sort(key=lambda item: (item["run_id"], item["mtime"]))
    return found


def _resolve_run(settings: Any, run_arg: str, mode: Optional[str]) -> dict:
    runs = _discover_runs(settings, mode)
    if not runs:
        raise ValueError("no candidate ledger runs found")
    if run_arg == "latest":
        return runs[-1]
    matches = [run for run in runs if run["run_id"] == run_arg]
    if not matches:
        matches = [run for run in runs if run["run_id"].startswith(run_arg)]
    if not matches:
        raise ValueError(f"run not found: {run_arg}")
    return matches[-1]


def _load_run(settings: Any, run: dict) -> dict:
    run_dir = Path(run["dir"])
    rows = _read_jsonl(run_dir / "candidates.jsonl")
    labels = {
        str(row.get("candidate_id")): row
        for row in _read_jsonl(run_dir / "labels.jsonl")
        if row.get("candidate_id")
    }
    trades_path = Path(settings.storage.run_root) / run["run_id"] / "trades.jsonl"
    trades = _read_jsonl(trades_path)
    broker_by_key: Dict[tuple, dict] = {}
    for row in trades:
        if row.get("event") not in ("open", "settlement"):
            continue
        ctx = row.get("signal_context") or {}
        ts = ctx.get("signal_timestamp")
        direction = str(row.get("direction") or "").upper()
        if ts is None:
            continue
        broker_by_key[(round(float(ts), 1), direction)] = row
    return {"rows": rows, "labels": labels, "trades": trades, "broker_by_key": broker_by_key}


def _asset_offsets(settings: Any) -> Dict[str, int]:
    offsets: Dict[str, int] = {}
    for lane in getattr(settings, "lanes", ()) or ():
        schedule = getattr(lane.asset, "schedule", None)
        if schedule is not None:
            offsets[lane.asset.symbol] = int(schedule.offset_minutes)
    asset = getattr(settings, "asset", None)
    if asset is not None:
        schedule = getattr(asset, "schedule", None)
        if schedule is not None:
            offsets.setdefault(asset.symbol, int(schedule.offset_minutes))
    return offsets


def _local_time(ts: float, offset_minutes: int) -> str:
    zone = timezone(timedelta(minutes=offset_minutes))
    return datetime.fromtimestamp(float(ts), tz=zone).strftime("%Y-%m-%d %H:%M:%S")


def _parse_time_filter(text: Optional[str], day: Optional[str], offset_minutes: int) -> Optional[float]:
    if not text:
        return None
    value = str(text).strip()
    if len(value) <= 8 and ":" in value:
        if day is None:
            return None
        value = f"{day} {value}"
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%H:%M:%S", "%H:%M"):
        try:
            parsed = datetime.strptime(value, fmt)
        except ValueError:
            continue
        if fmt.startswith("%H"):
            if day is None:
                return None
            continue
        zone = timezone(timedelta(minutes=offset_minutes))
        return parsed.replace(tzinfo=zone).timestamp()
    try:
        return float(value)
    except ValueError:
        return None


def _candidate_index(rows: Sequence[dict], selector: str) -> tuple[int, dict]:
    selector = str(selector)
    for index, row in enumerate(rows):
        if str(row.get("candidate_id")) == selector:
            return index, row
    try:
        number = int(selector)
    except ValueError as exc:
        raise ValueError(f"candidate not found: {selector}") from exc
    if 1 <= number <= len(rows):
        return number - 1, rows[number - 1]
    if 0 <= number < len(rows):
        return number, rows[number]
    raise ValueError(f"candidate index out of range: {selector}")


def _outcome_for(row: dict, data: dict) -> str:
    label = data["labels"].get(str(row.get("candidate_id")))
    if label:
        if label.get("missing"):
            return "label missing"
        if label.get("win") is True:
            return "label WIN"
        if label.get("win") is False:
            return "label LOSS"
    broker = data["broker_by_key"].get(
        (
            round(float(row.get("timestamp") or 0.0), 1),
            str(row.get("direction") or "").upper(),
        )
    )
    if broker:
        outcome = broker.get("outcome") or broker.get("status")
        if outcome:
            return f"broker {outcome}"
    return "unresolved"


def _candidate_header(row: dict, offset_minutes: int) -> str:
    ts = float(row.get("timestamp") or 0.0)
    return (
        f"{_local_time(ts, offset_minutes)} | {row.get('asset')} | "
        f"event {row.get('event_id')} {row.get('reading')} "
        f"{row.get('direction')} @ {row.get('trigger_level')} | "
        f"score={row.get('score')} prob={row.get('probability')} "
        f"min={row.get('min_score')} admitted={row.get('admitted')} "
        f"reason={row.get('reason')}"
    )


def _summary_groups(rows: Sequence[dict], labels: Mapping[str, dict]) -> Dict[str, Dict[str, dict]]:
    def getter(path: Sequence[str]):
        def _get(row: dict) -> str:
            card = row.get("context_card") or {}
            value: Any = card
            for key in path:
                if not isinstance(value, Mapping):
                    value = None
                    break
                value = value.get(key)
            if value is None:
                return "n/a"
            if isinstance(value, bool):
                return "true" if value else "false"
            return str(value)
        return _get

    groups = {
        "location.position_vs_value": getter(("location", "position_vs_value")),
        "auction_state.label": getter(("auction_state", "label")),
        "structure.short_term": getter(("structure", "short_term")),
        "structure.breakout_state": getter(("structure", "breakout_state")),
        "volatility.state": getter(("volatility", "state")),
        "tick_walk_180s.trend_label": getter(("tick_walk_180s", "trend_label")),
        "tick_walk_180s.against_side": getter(("tick_walk_180s", "against_side")),
        "session.phase": getter(("session", "phase")),
    }
    result: Dict[str, Dict[str, dict]] = {}
    for group_name, getter_fn in groups.items():
        buckets: Dict[str, dict] = {}
        for row in rows:
            key = getter_fn(row)
            bucket = buckets.setdefault(key, {"candidates": 0, "labelled": 0, "wins": 0, "admitted": 0})
            bucket["candidates"] += 1
            if row.get("admitted"):
                bucket["admitted"] += 1
            label = labels.get(str(row.get("candidate_id")))
            if label and not label.get("missing") and label.get("win") is not None:
                bucket["labelled"] += 1
                if label.get("win") is True:
                    bucket["wins"] += 1
        for bucket in buckets.values():
            labelled = bucket["labelled"]
            bucket["win_rate"] = (bucket["wins"] / labelled) if labelled else None
        result[group_name] = dict(sorted(buckets.items(), key=lambda item: (-item[1]["candidates"], item[0])))
    return result


def _summary_markdown(groups: Dict[str, Dict[str, dict]]) -> str:
    lines = [
        "# Context card summary",
        "",
        "| Group | Value | Candidates | Admitted | Labelled | Wins | Win rate |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for group, buckets in groups.items():
        for value, bucket in buckets.items():
            rate = bucket.get("win_rate")
            rate_text = "n/a" if rate is None else f"{rate * 100:.1f}%"
            lines.append(
                f"| {group} | {value} | {bucket['candidates']} | {bucket['admitted']} | "
                f"{bucket['labelled']} | {bucket['wins']} | {rate_text} |"
            )
    return "\n".join(lines)


def _decision_paths(settings: Any, run: dict) -> tuple[Path, Path]:
    base = Path(settings.storage.decision_root) / str(run["mode"]) / str(run["run_id"])
    return base / "decisions.jsonl", base / "labels.jsonl"


def _load_journal(settings: Any, run: dict) -> tuple[List[dict], Dict[str, dict]]:
    decisions_path, labels_path = _decision_paths(settings, run)
    decisions = _read_jsonl(decisions_path)
    labels = {
        str(row.get("decision_id")): row
        for row in _read_jsonl(labels_path)
        if row.get("decision_id")
    }
    # Replay decisions live under data/decisions/replay/{run_id}; include them
    # in journal analytics so the learning loop sees both auto and replay rows.
    replay_base = Path(settings.storage.decision_root) / "replay" / str(run["run_id"])
    replay_decisions = _read_jsonl(replay_base / "decisions.jsonl")
    if replay_decisions:
        decisions.extend(replay_decisions)
    for row in _read_jsonl(replay_base / "labels.jsonl"):
        if row.get("decision_id"):
            labels[str(row.get("decision_id"))] = row
    return decisions, labels


def _journal_outcome(decision: Mapping[str, Any], labels: Mapping[str, dict], ledger_labels: Mapping[str, dict]) -> str:
    label = labels.get(str(decision.get("decision_id")))
    if label and not label.get("missing") and label.get("outcome"):
        return str(label.get("outcome"))
    if label and label.get("missing"):
        return "missing"
    return "unlabelled"


def _journal_summary(decisions: Sequence[dict], labels: Mapping[str, dict], payout: float) -> dict:
    actions: Counter = Counter()
    workflows: Counter = Counter()
    engine_modes: Counter = Counter()
    execution_policies: Counter = Counter()
    primary_reasons: Counter = Counter()
    reason_codes: Counter = Counter()
    buckets: dict[str, dict] = {}
    reasons: dict[str, dict] = {}

    def bucket_stats(store: dict, key: str) -> dict:
        return store.setdefault(
            key,
            {"n": 0, "wins": 0, "losses": 0, "draws": 0, "labelled": 0},
        )

    for row in decisions:
        action = str(row.get("action") or "skip")
        actions[action] += 1
        workflows[str(row.get("workflow") or "auto")] += 1
        engine_modes[str(row.get("engine_mode") or "manual")] += 1
        execution_policies[str(row.get("execution_policy") or "")] += 1
        primary = str(row.get("primary_reason") or "unscored")
        primary_reasons[primary] += 1
        for code in row.get("reason_codes") or []:
            reason_codes[str(code)] += 1
        outcome = _journal_outcome(row, labels, {})
        if outcome in ("win", "loss", "draw"):
            for store, key in ((reasons, primary),):
                bucket = bucket_stats(store, key)
                bucket["n"] += 1
                bucket["labelled"] += 1
                bucket[{"win": "wins", "loss": "losses", "draw": "draws"}[outcome]] += 1
            bucket_key = str(row.get("probability_band") or "unknown")
            bucket = bucket_stats(buckets, bucket_key)
            bucket["n"] += 1
            bucket["labelled"] += 1
            bucket[{"win": "wins", "loss": "losses", "draw": "draws"}[outcome]] += 1
    def finalize(store: dict) -> dict:
        result = {}
        for key, bucket in sorted(store.items()):
            wins = int(bucket.get("wins", 0))
            losses = int(bucket.get("losses", 0))
            decided = wins + losses
            win_rate = (wins / decided) if decided else None
            result[key] = {
                **bucket,
                "win_rate": None if win_rate is None else round(win_rate, 6),
                "ev": None
                if win_rate is None
                else round(win_rate * (1.0 + payout) - 1.0, 6),
            }
        return result

    return {
        "schema_version": "1.0.0",
        "decisions": len(decisions),
        "actions": dict(actions),
        "workflows": dict(workflows),
        "engine_modes": dict(engine_modes),
        "execution_policies": dict(execution_policies),
        "primary_reasons": dict(primary_reasons),
        "reason_codes": dict(reason_codes),
        "by_primary_reason": finalize(reasons),
        "by_probability_band": finalize(buckets),
        "payout": payout,
    }


def _journal_markdown(summary: Mapping[str, Any], run_id: str) -> str:
    lines = [
        f"# Decision journal - {run_id}",
        "",
        f"- decisions: {summary.get('decisions')}",
        f"- actions: {summary.get('actions')}",
        f"- workflows: {summary.get('workflows')}",
        f"- engine_modes: {summary.get('engine_modes')}",
        f"- execution_policies: {summary.get('execution_policies')}",
        f"- reason codes: {summary.get('reason_codes')}",
        "",
        "## By primary reason",
        "",
        "| Reason | n | wins | losses | win% | EV |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for key, bucket in (summary.get("by_primary_reason") or {}).items():
        wr = bucket.get("win_rate")
        ev = bucket.get("ev")
        lines.append(
            f"| {key} | {bucket.get('n', 0)} | {bucket.get('wins', 0)} | "
            f"{bucket.get('losses', 0)} | {'n/a' if wr is None else f'{wr*100:.1f}%'} | "
            f"{'n/a' if ev is None else f'{ev:+.4f}'} |"
        )
    lines.extend(
        [
            "",
            "## By probability band",
            "",
            "| Band | n | wins | losses | win% | EV |",
            "|---|---:|---:|---:|---:|---:|",
        ]
    )
    for key, bucket in (summary.get("by_probability_band") or {}).items():
        wr = bucket.get("win_rate")
        ev = bucket.get("ev")
        lines.append(
            f"| {key} | {bucket.get('n', 0)} | {bucket.get('wins', 0)} | "
            f"{bucket.get('losses', 0)} | {'n/a' if wr is None else f'{wr*100:.1f}%'} | "
            f"{'n/a' if ev is None else f'{ev:+.4f}'} |"
        )
    return "\n".join(lines)


def _candidate_key(row: Mapping[str, Any]) -> tuple:
    return (
        str(row.get("asset") or ""),
        round(float(row.get("timestamp") or 0.0), 1),
        int(row.get("event_id") or 0),
        str(row.get("reading") or "").lower(),
        str(row.get("direction") or "").upper(),
    )


def _compare_manual_model(
    decisions: Sequence[dict],
    data: dict,
    *,
    threshold: float,
    payout: float,
    model: str = "v4",
) -> dict:
    by_key = {_candidate_key(row): row for row in data["rows"]}
    by_id = {
        str(row.get("candidate_id")): row
        for row in data["rows"]
        if row.get("candidate_id")
    }
    quadrants = {
        "both_take": {"n": 0, "wins": 0, "losses": 0},
        "manual_only": {"n": 0, "wins": 0, "losses": 0},
        "model_only": {"n": 0, "wins": 0, "losses": 0},
        "both_skip": {"n": 0, "wins": 0, "losses": 0},
    }
    unmatched = 0
    unavailable_model_rows = 0
    for decision in decisions:
        candidate = by_id.get(str(decision.get("candidate_id"))) or by_key.get(
            _candidate_key(decision)
        )
        if candidate is None:
            unmatched += 1
            continue
        opinion = decision.get("model_opinion") or {}
        trained = opinion.get("trained") if isinstance(opinion, Mapping) else None
        prob = None
        if isinstance(trained, Mapping):
            prob = trained.get("filter_probability", trained.get("probability"))
        if prob is None:
            prob = candidate.get("filter_probability")
        if prob is None and candidate.get("calibrated"):
            prob = candidate.get("probability")
        if prob is None:
            unavailable_model_rows += 1
            continue
        manual_take = str(decision.get("action")) == "take"
        model_take = float(prob) >= float(threshold)
        key = (
            "both_take"
            if manual_take and model_take
            else "manual_only"
            if manual_take
            else "model_only"
            if model_take
            else "both_skip"
        )
        label = data["labels"].get(str(candidate.get("candidate_id")))
        if label and not label.get("missing") and label.get("win") is not None:
            bucket = quadrants[key]
            bucket["n"] += 1
            if label.get("win") is True:
                bucket["wins"] += 1
            else:
                bucket["losses"] += 1
    for bucket in quadrants.values():
        decided = bucket["wins"] + bucket["losses"]
        bucket["win_rate"] = round(bucket["wins"] / decided, 6) if decided else None
        bucket["ev"] = (
            round(bucket["win_rate"] * (1.0 + payout) - 1.0, 6)
            if decided
            else None
        )
    return {
        "model": str(model),
        "threshold": threshold,
        "payout": payout,
        "unmatched_decisions": unmatched,
        "unavailable_model_rows": unavailable_model_rows,
        "quadrants": quadrants,
    }


def _resolve_bar_frame(rows: Sequence[dict], data: dict, decisions: Sequence[dict] | None):
    """Make replay rows from decision journal or accepted ledger candidates."""
    if decisions:
        by_key = {_candidate_key(row): row for row in rows}
        replay = []
        for decision in decisions:
            candidate = by_key.get(_candidate_key(decision))
            replay.append(
                {
                    "decision": decision,
                    "candidate": candidate,
                    "label": data["labels"].get(str((candidate or {}).get("candidate_id")))
                    if candidate
                    else None,
                    "outcome": None,
                }
            )
        return replay
    replay = []
    for row in rows:
        if not row.get("admitted"):
            continue
        replay.append(
            {
                "decision": None,
                "candidate": row,
                "label": data["labels"].get(str(row.get("candidate_id"))),
                "outcome": None,
            }
        )
    return replay


def _simulate_decision_backtest(
    decisions: Sequence[dict],
    labels: Mapping[str, dict],
    *,
    payout: float,
    base_stake: float,
    stake_mode: str,
    max_multiplier: float,
    stake_step: float,
    band_caps: Mapping[str, float],
) -> dict:
    ordered = sorted(
        decisions,
        key=lambda row: (str(row.get("asset") or ""), float(row.get("timestamp") or 0.0)),
    )
    trades = []
    last_entry: dict[str, float] = {}
    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    streak = 0
    max_streak = 0
    for decision in ordered:
        if str(decision.get("action")) != "take":
            continue
        outcome = _journal_outcome(decision, labels, {})
        if outcome not in ("win", "loss", "draw"):
            continue
        asset = str(decision.get("asset") or "")
        timestamp = float(decision.get("timestamp") or 0.0)
        if asset in last_entry and timestamp - last_entry[asset] < 60.0:
            continue
        last_entry[asset] = timestamp
        playbook = decision.get("playbook") or {}
        band = str(playbook.get("band") or "")
        conviction = float(playbook.get("conviction") or 0.0)
        if stake_mode == "dynamic":
            cap = min(float(max_multiplier), float(band_caps.get(band, 1.0) or 1.0))
            multiplier = 1.0 + (cap - 1.0) * max(0.0, min(1.0, conviction))
            raw = base_stake * multiplier
            stake = math.floor((raw / stake_step) + 1e-9) * stake_step
            stake = round(max(base_stake, min(raw, stake)), 6)
        else:
            stake = float(base_stake)
        pnl = 0.0
        if outcome == "win":
            pnl = stake * payout
        elif outcome == "loss":
            pnl = -stake
        equity += pnl
        peak = max(peak, equity)
        max_dd = min(max_dd, equity - peak)
        if outcome == "win":
            streak = 0
        elif outcome == "loss":
            streak += 1
            max_streak = max(max_streak, streak)
        trades.append(
            {
                "decision_id": decision.get("decision_id"),
                "asset": asset,
                "timestamp": timestamp,
                "action": decision.get("action"),
                "outcome": outcome,
                "stake": stake,
                "pnl": round(pnl, 6),
                "primary_reason": decision.get("primary_reason"),
            }
        )
    wins = sum(1 for trade in trades if trade["outcome"] == "win")
    losses = sum(1 for trade in trades if trade["outcome"] == "loss")
    decided = wins + losses
    return {
        "schema_version": "1.0.0",
        "stake_mode": stake_mode,
        "base_stake": base_stake,
        "payout": payout,
        "trades": len(trades),
        "wins": wins,
        "losses": losses,
        "win_rate": round(wins / decided, 6) if decided else None,
        "pnl": round(equity, 6),
        "max_drawdown": round(max_dd, 6),
        "max_losing_streak": max_streak,
        "trade_rows": trades,
    }


def _dataset_rows(
    decisions: Sequence[dict],
    rows: Sequence[dict],
    labels: Mapping[str, dict],
) -> List[dict]:
    by_key = {_candidate_key(row): row for row in rows}
    by_id = {
        str(row.get("candidate_id")): row
        for row in rows
        if row.get("candidate_id")
    }
    output = []
    for decision in decisions:
        candidate = by_id.get(str(decision.get("candidate_id"))) or by_key.get(
            _candidate_key(decision)
        )
        label = (
            labels.get(str(candidate.get("candidate_id")))
            if candidate is not None
            else None
        )
        output.append(
            {
                "decision_id": decision.get("decision_id"),
                "candidate_id": (candidate or {}).get("candidate_id"),
                "timestamp": decision.get("timestamp"),
                "asset": decision.get("asset"),
                "event_id": decision.get("event_id"),
                "reading": decision.get("reading"),
                "direction": decision.get("direction"),
                "action": decision.get("action"),
                "reason_codes": decision.get("reason_codes"),
                "primary_reason": decision.get("primary_reason"),
                "scores": decision.get("scores"),
                "manual_probability": decision.get("manual_probability"),
                "probability_band": decision.get("probability_band"),
                "playbook": decision.get("playbook"),
                "model_opinion": decision.get("model_opinion"),
                "profile": decision.get("profile"),
                "scores_raw": candidate.get("scores") if candidate else None,
                "context_card": (candidate or {}).get("context_card"),
                "label": label,
                "outcome": (label or {}).get("outcome"),
                "win": (label or {}).get("win"),
            }
        )
    return output


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools manual",
        description="Read-only manual walk of event-driven candidates and context cards.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--run", default="latest", help="run id or 'latest'")
        p.add_argument("--mode", choices=("live", "demo", "paper"), default=None)
        p.add_argument("--json", action="store_true", help="print JSON")

    inspect = sub.add_parser("inspect", help="Inspect one candidate's context card")
    add_common(inspect)
    inspect.add_argument("--candidate", required=True, help="candidate id or 1-based index")
    inspect.add_argument("--format", choices=("text", "md"), default="text")

    walk = sub.add_parser("walk", help="Walk a session candidate by candidate")
    add_common(walk)
    walk.add_argument("--asset", default=None)
    walk.add_argument("--from", dest="time_from", default=None, help="local time HH:MM or ISO")
    walk.add_argument("--to", dest="time_to", default=None, help="local time HH:MM or ISO")
    walk.add_argument("--date", default=None, help="local date YYYY-MM-DD for HH:MM filtering")
    walk.add_argument("--admitted", action="store_true", help="show only admitted candidates")
    walk.add_argument("--limit", type=int, default=0, help="maximum candidates to show (0 = all)")
    walk.add_argument("--reveal", action="store_true", help="show 60s label / broker outcome")
    walk.add_argument("--format", choices=("text", "md"), default="text")

    summary = sub.add_parser("summary", help="Group candidates by context card labels")
    add_common(summary)
    summary.add_argument("--asset", default=None)
    summary.add_argument("--admitted", action="store_true")
    summary.add_argument("--format", choices=("text", "md"), default="md")

    journal = sub.add_parser("journal", help="Summarise the decision journal and reason codes")
    add_common(journal)
    journal.add_argument("--asset", default=None)
    journal.add_argument("--format", choices=("text", "md"), default="md")
    journal.add_argument("--payout", type=float, default=None)

    compare = sub.add_parser("compare", help="Compare manual decisions with model opinion")
    add_common(compare)
    compare.add_argument("--model", default="v4")
    compare.add_argument("--threshold", type=float, default=0.5376)
    compare.add_argument("--payout", type=float, default=None)

    replay = sub.add_parser("replay", help="Interactive replay with hidden labels and reveal")
    add_common(replay)
    replay.add_argument("--asset", default=None)
    replay.add_argument("--from", dest="time_from", default=None, help="local time HH:MM or ISO")
    replay.add_argument("--to", dest="time_to", default=None, help="local time HH:MM or ISO")
    replay.add_argument("--date", default=None, help="local date YYYY-MM-DD for HH:MM filtering")
    replay.add_argument("--limit", type=int, default=0, help="maximum candidates to replay")
    replay.add_argument("--write", action="store_true", help="append replay decisions to decision journal")

    backtest = sub.add_parser("backtest", help="Replay/backtest manual decisions or admitted ledger candidates")
    add_common(backtest)
    backtest.add_argument("--asset", default=None)
    backtest.add_argument("--from", dest="time_from", default=None)
    backtest.add_argument("--to", dest="time_to", default=None)
    backtest.add_argument("--date", default=None)
    backtest.add_argument("--limit", type=int, default=0)
    backtest.add_argument(
        "--source", choices=("auto", "decisions", "ledger"), default="auto"
    )
    backtest.add_argument("--stake-mode", choices=("fixed", "dynamic"), default="fixed")
    backtest.add_argument("--max-multiplier", type=float, default=2.0)
    backtest.add_argument("--payout", type=float, default=None)
    backtest.add_argument("--output", default=None)

    dataset = sub.add_parser("dataset", help="Build a manual-decision learning dataset JSONL")
    add_common(dataset)
    dataset.add_argument("--asset", default=None)
    dataset.add_argument("--output", default=None)

    fit = sub.add_parser(
        "fit-profiles",
        help="Fit gold manual profiles from a discovery parquet (offline, data-derived)",
    )
    fit.add_argument("--asset", default="XAUUSD_op")
    fit.add_argument("--parquet", default=None)
    fit.add_argument("--payout", type=float, default=0.86)
    fit.add_argument("--no-write", action="store_true", help="report only; do not rewrite profiles")
    fit.add_argument("--json", action="store_true")

    offline = sub.add_parser(
        "offline-backtest",
        help="Backtest saved manual profiles on a discovery parquet split-by-split",
    )
    offline.add_argument("--asset", default="XAUUSD_op")
    offline.add_argument("--parquet", default=None)
    offline.add_argument("--profile", action="append", default=None)
    offline.add_argument("--payout", type=float, default=0.86)
    offline.add_argument("--json", action="store_true")

    trained_risk = sub.add_parser(
        "fit-trained-risk",
        help="Derive pinned condition-risk profiles for trained asset lanes (offline)",
    )
    trained_risk.add_argument("--asset", action="append", default=None)
    trained_risk.add_argument("--payout", type=float, default=0.86)
    trained_risk.add_argument("--no-write", action="store_true")
    trained_risk.add_argument("--json", action="store_true")

    search = sub.add_parser(
        "search-profiles",
        help="Search three tiered manual profiles (conservative/balanced/aggressive) on discovery",
    )
    search.add_argument("--asset", default="XAUUSD_op")
    search.add_argument("--parquet", default=None)
    search.add_argument("--payout", type=float, default=0.86)
    search.add_argument("--no-write", action="store_true")
    search.add_argument("--json", action="store_true")

    validate = sub.add_parser(
        "validate-profiles",
        help="Read-only single validation of frozen profiles on holdout/live",
    )
    validate.add_argument("--asset", default="XAUUSD_op")
    validate.add_argument("--parquet", default=None)
    validate.add_argument("--payout", type=float, default=0.86)
    validate.add_argument("--no-write", action="store_true")
    validate.add_argument("--json", action="store_true")

    check_search = sub.add_parser(
        "check-search",
        help="Read-only preflight for one asset manual-profile search",
    )
    check_search.add_argument("--asset", default="XAUUSD_op")
    check_search.add_argument("--parquet", default=None)
    check_search.add_argument("--payout", type=float, default=0.86)
    check_search.add_argument("--json", action="store_true")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    args = _parser().parse_args(list(argv) if argv is not None else None)
    if args.command == "check-search":
        from tools.manual.validation import check_search
        from tools.manual.v2_profiles import default_parquet_for

        parquet = Path(args.parquet) if args.parquet else default_parquet_for(
            str(args.asset)
        )
        if not parquet.is_absolute():
            parquet = ROOT / parquet
        report = check_search(
            str(args.asset), parquet_path=parquet, payout=float(args.payout)
        )
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True, default=str))
        else:
            print(
                f"check-search {args.asset}: "
                f"{'READY' if report.get('ready') else 'NOT READY'}"
            )
            for reason in report.get("reasons") or []:
                print(f"  - {reason}")
            disc = report.get("discovery") or {}
            print(
                f"  discovery rows={disc.get('raw_rows')} matched={disc.get('matched_rows')} "
                f"active_hours={disc.get('active_hours')} "
                f"oof_max_probability={disc.get('max_oof_probability')} "
                f"above_breakeven={disc.get('oof_probability_above_breakeven_rows')}"
            )
        return 0
    if args.command == "validate-profiles":
        from tools.manual.validation import validate_profiles
        from tools.manual.v2_profiles import default_parquet_for

        parquet = Path(args.parquet) if args.parquet else default_parquet_for(
            str(args.asset)
        )
        if not parquet.is_absolute():
            parquet = ROOT / parquet
        report = validate_profiles(
            parquet,
            asset=str(args.asset),
            payout=float(args.payout),
            write=not bool(args.no_write),
        )
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True, default=str))
        else:
            if args.no_write:
                print(
                    "profile validation report (not written): "
                    f"profiles={sorted((report.get('profiles') or {}).keys())}"
                )
            else:
                print(
                    "profile validation written: "
                    f"{ROOT / 'data' / 'analysis' / 'manual' / str(args.asset) / 'profile_validation.json'}"
                )
        return 0
    if args.command in ("fit-profiles", "offline-backtest", "fit-trained-risk", "search-profiles"):
        from tools.manual.offline import (
            DEFAULT_PARQUET,
            backtest_saved_profiles,
            fit_profiles,
            fit_trained_risk_profiles,
        )
        from tools.manual.search import search_profiles

        try:
            if args.command in ("search-profiles", "fit-profiles"):
                from tools.manual.v2_profiles import default_parquet_for

                asset_name = str(getattr(args, "asset", "XAUUSD_op") or "XAUUSD_op")
                parquet = (
                    Path(args.parquet)
                    if args.parquet
                    else default_parquet_for(asset_name)
                )
                if not parquet.is_absolute():
                    parquet = ROOT / parquet
                report = search_profiles(
                    parquet,
                    asset=asset_name,
                    payout=float(args.payout),
                    report_write=True,
                    write_profiles=not bool(args.no_write),
                )
                if args.json:
                    print(json.dumps(report, indent=2, sort_keys=True, default=str))
                else:
                    print(
                        "profile search written: "
                        + (
                            f"{report['written_profiles']}"
                            if report.get("written_profiles")
                            else "report only (no feasible profiles written)"
                        )
                    )
                return 0
            if args.command == "fit-trained-risk":
                report = fit_trained_risk_profiles(
                    assets=args.asset,
                    payout=float(args.payout),
                    write=not bool(args.no_write),
                )
                if args.json:
                    print(json.dumps(report, indent=2, sort_keys=True, default=str))
                else:
                    print(
                        f"trained risk profiles written for: "
                        f"{', '.join(sorted(report['assets']))}"
                    )
                return 0
            parquet = Path(args.parquet) if args.parquet else DEFAULT_PARQUET
            if not parquet.is_absolute():
                parquet = ROOT / parquet
            if args.command == "fit-profiles":
                report = fit_profiles(
                    parquet,
                    payout=float(args.payout),
                    write=not bool(args.no_write),
                )
                if args.json:
                    print(json.dumps(report, indent=2, sort_keys=True, default=str))
                else:
                    from tools.manual.offline import render_fit_markdown

                    print(render_fit_markdown(report))
                return 0
            report = backtest_saved_profiles(
                parquet,
                profile_ids=args.profile,
                payout=float(args.payout),
            )
            if args.json:
                print(json.dumps(report, indent=2, sort_keys=True, default=str))
            else:
                from tools.manual.offline import render_backtest_markdown

                print(render_backtest_markdown(report))
            return 0
        except (OSError, ValueError) as exc:
            print(f"manual: {exc}", file=sys.stderr)
            return 2
    try:
        settings = load_settings("settings.json", repo_root=ROOT)
        run = _resolve_run(settings, args.run, args.mode)
        data = _load_run(settings, run)
    except (SettingsError, OSError, ValueError) as exc:
        print(f"manual: {exc}", file=sys.stderr)
        return 2
    rows: List[dict] = data["rows"]
    offsets = _asset_offsets(settings)
    default_offset = int(next(iter(offsets.values()))) if offsets else 0
    default_payout = float(
        getattr(getattr(settings, "execution", None), "payout", None) or 0.86
    )

    def _filter_rows(asset=None, time_from=None, time_to=None, date_value=None, limit=0):
        result = []
        for index, row in enumerate(rows):
            if asset and str(row.get("asset")) != asset:
                continue
            offset = int(offsets.get(str(row.get("asset")), default_offset))
            ts = float(row.get("timestamp") or 0.0)
            day = date_value or _local_time(ts, offset)[:10]
            t_from = _parse_time_filter(time_from, day, offset)
            t_to = _parse_time_filter(time_to, day, offset)
            if t_from is not None and ts < t_from:
                continue
            if t_to is not None and ts > t_to:
                continue
            result.append((index, row, offset))
        if limit and limit > 0:
            result = result[:limit]
        return result

    if args.command == "inspect":
        try:
            index, row = _candidate_index(rows, args.candidate)
        except ValueError as exc:
            print(f"manual: {exc}", file=sys.stderr)
            return 2
        card = row.get("context_card")
        if args.json:
            print(json.dumps({"candidate": row, "label": data["labels"].get(str(row.get("candidate_id")))}, indent=2, sort_keys=True))
            return 0
        offset = int(offsets.get(str(row.get("asset")), default_offset))
        print(f"# Candidate {index + 1}: {row.get('candidate_id')}")
        print(_candidate_header(row, offset))
        print(f"outcome: {_outcome_for(row, data)}")
        if row.get("context_card") is not None:
            print()
            if args.format == "md":
                print(render_context_card_markdown(card))
            else:
                print(render_context_card_text(card))
        else:
            print("\n_No context card recorded (legacy ledger row)._")
        return 0

    if args.command == "summary":
        filtered = [
            row
            for row in rows
            if (not args.asset or str(row.get("asset")) == args.asset)
            and (not args.admitted or row.get("admitted"))
        ]
        groups = _summary_groups(filtered, data["labels"])
        if args.json:
            print(json.dumps({"run_id": run["run_id"], "groups": groups}, indent=2, sort_keys=True))
            return 0
        print(_summary_markdown(groups))
        return 0

    if args.command == "journal":
        decisions, labels = _load_journal(settings, run)
        if args.asset:
            decisions = [
                row for row in decisions if str(row.get("asset")) == args.asset
            ]
        if not decisions:
            payload = {"run_id": run["run_id"], "decisions": 0, "message": "no decision journal rows"}
            print(json.dumps(payload, indent=2, sort_keys=True) if args.json else payload["message"])
            return 0
        payout = float(args.payout if args.payout is not None else default_payout)
        summary = _journal_summary(decisions, labels, payout)
        if args.json:
            print(json.dumps(summary, indent=2, sort_keys=True))
            return 0
        print(_journal_markdown(summary, run["run_id"]))
        return 0

    if args.command == "compare":
        decisions, labels = _load_journal(settings, run)
        if not decisions:
            print("no decision journal rows", file=sys.stderr)
            return 2
        payout = float(args.payout if args.payout is not None else default_payout)
        result = _compare_manual_model(
            decisions,
            data,
            threshold=float(args.threshold),
            payout=payout,
            model=str(args.model),
        )
        if args.json:
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0
        print(f"# Manual vs {args.model} comparison - {run['run_id']}")
        print(
            f"model={result.get('model')} threshold={result['threshold']} "
            f"payout={result['payout']} unmatched={result['unmatched_decisions']} "
            f"unavailable_model_rows={result.get('unavailable_model_rows', 0)}"
        )
        for label, bucket in result["quadrants"].items():
            wr = bucket.get("win_rate")
            ev = bucket.get("ev")
            print(
                f"- {label}: n={bucket['n']} wins={bucket['wins']} losses={bucket['losses']} "
                f"win_rate={'n/a' if wr is None else f'{wr*100:.1f}%'} "
                f"ev={'n/a' if ev is None else f'{ev:+.4f}'}"
            )
        return 0

    if args.command == "replay":
        filtered = _filter_rows(
            asset=args.asset,
            time_from=args.time_from,
            time_to=args.time_to,
            date_value=args.date,
            limit=args.limit,
        )
        replay_journal = (
            DecisionJournal(
                source="replay",
                run_id=str(run["run_id"]),
                root=Path(settings.storage.decision_root),
                assets=settings.symbols,
            )
            if args.write
            else None
        )
        print(f"# Manual replay - run {run['run_id']} ({args.mode or run['mode']})")
        print("Commands: take|skip|watch [reason_code ...] [score=N] [prob=P]  (q to quit)")
        try:
            for index, row, offset in filtered:
                print()
                print(f"## {index + 1}. {row.get('candidate_id')}")
                print(_candidate_header(row, offset))
                card = row.get("context_card")
                if card is not None:
                    print(render_context_card_text(card))
                try:
                    line = input("decision> ").strip()
                except (EOFError, KeyboardInterrupt):
                    break
                if line.lower() in ("q", "quit", "exit"):
                    break
                tokens = line.split()
                action = tokens[0].lower() if tokens else "skip"
                if action not in ("take", "skip", "watch"):
                    print("invalid action; recording skip")
                    action = "skip"
                reason_tokens = []
                manual_score = None
                manual_prob = None
                for token in tokens[1:]:
                    lowered = token.lower()
                    if lowered.startswith("score="):
                        try:
                            manual_score = float(token.split("=", 1)[1])
                        except ValueError:
                            pass
                    elif lowered.startswith("prob="):
                        try:
                            manual_prob = float(token.split("=", 1)[1])
                        except ValueError:
                            pass
                    else:
                        if lowered == "news":
                            lowered = "news_window"
                        if lowered in DECISION_REASON_CODES or lowered in (
                            "location",
                            "context_mismatch",
                            "no_trigger",
                            "invalidation_unclear",
                            "against_trend",
                            "model_disagreement",
                            "volatility_unsuitable",
                        ):
                            reason_tokens.append(lowered)
                action_reason = f"manual_{action}"
                reason_codes = normalize_reason_codes(
                    [*reason_tokens, action_reason], action_reason
                )
                outcome = _outcome_for(row, data)
                print(f"Revealed outcome: {outcome}")
                if replay_journal is not None:
                    decision_id = replay_journal.record(
                        timestamp=float(row.get("timestamp") or 0.0),
                        asset=str(row.get("asset") or ""),
                        entry_price=float(row.get("entry_price") or 0.0),
                        candidate_id=row.get("candidate_id"),
                        event_id=row.get("event_id"),
                        reading=row.get("reading"),
                        direction=row.get("direction"),
                        trigger_level=row.get("trigger_level"),
                        workflow="replay",
                        execution_policy="signal_only",
                        engine_mode="manual",
                        action=action,
                        reason_codes=reason_codes,
                        primary_reason=action_reason,
                        scores=(
                            {"manual_score": manual_score}
                            if manual_score is not None
                            else {}
                        ),
                        manual_probability=manual_prob,
                        probability_band=None,
                        decision_source="manual_replay",
                        operator_note="",
                        context_card=card,
                        schedule_label=False,
                    )
                    label = data["labels"].get(str(row.get("candidate_id"))) or {}
                    if label and not label.get("missing"):
                        win = label.get("win")
                        delta_value = label.get("delta_price")
                        if win is True:
                            label_outcome = "win"
                        elif win is False:
                            label_outcome = "loss"
                        elif delta_value is not None and abs(float(delta_value)) <= 1e-12:
                            label_outcome = "draw"
                        else:
                            label_outcome = "unknown"
                        replay_journal.write_known_label(
                            str(decision_id),
                            outcome=label_outcome,
                            win=win,
                            label_timestamp=label.get("label_timestamp"),
                            label_expiry=(
                                None
                                if label.get("label_timestamp") is None
                                else float(row.get("timestamp") or 0.0) + 60.0
                            ),
                            price=label.get("price"),
                            delta_price=delta_value,
                            missing=False,
                        )
                    else:
                        replay_journal.write_known_label(
                            str(decision_id),
                            outcome="missing",
                            win=None,
                            label_expiry=float(row.get("timestamp") or 0.0) + 60.0,
                            missing=True,
                        )
        finally:
            if replay_journal is not None:
                replay_journal.close()
        if replay_journal is not None:
            print(
                "\nReplay decisions written: "
                f"{replay_journal.directory / 'decisions.jsonl'}"
            )
        return 0

    if args.command == "backtest":
        decisions, journal_labels = _load_journal(settings, run)
        source = args.source
        if source == "auto":
            source = "decisions" if decisions else "ledger"
        payout = float(args.payout if args.payout is not None else default_payout)
        if args.asset:
            decisions = [row for row in decisions if str(row.get("asset")) == args.asset]
        if source == "decisions":
            if not decisions:
                print("no decision journal rows", file=sys.stderr)
                return 2
            # Apply basic asset/time filters to decisions.
            filtered_decisions = []
            for row in decisions:
                ts = float(row.get("timestamp") or 0.0)
                offset = int(offsets.get(str(row.get("asset")), default_offset))
                day = args.date or _local_time(ts, offset)[:10]
                t_from = _parse_time_filter(args.time_from, day, offset)
                t_to = _parse_time_filter(args.time_to, day, offset)
                if t_from is not None and ts < t_from:
                    continue
                if t_to is not None and ts > t_to:
                    continue
                filtered_decisions.append(row)
            if args.limit and args.limit > 0:
                filtered_decisions = filtered_decisions[: args.limit]
            ledger_labels = journal_labels
            simulate_decisions = filtered_decisions
        else:
            filtered = _filter_rows(
                asset=args.asset,
                time_from=args.time_from,
                time_to=args.time_to,
                date_value=args.date,
                limit=args.limit,
            )
            simulate_decisions = []
            for _, row, _ in filtered:
                if not row.get("admitted"):
                    continue
                label = data["labels"].get(str(row.get("candidate_id"))) or {}
                simulate_decisions.append(
                    {
                        "decision_id": row.get("candidate_id"),
                        "timestamp": row.get("timestamp"),
                        "asset": row.get("asset"),
                        "action": "take",
                        "primary_reason": "signal_selected",
                        "playbook": {},
                    }
                )
            ledger_labels = {
                str(row.get("candidate_id")): data["labels"].get(str(row.get("candidate_id")))
                for row in rows
                if data["labels"].get(str(row.get("candidate_id")))
            }
        matcher_policy_path = (
            Path(ROOT) / "config" / "playbooks" / "matcher-policy.json"
        )
        band_caps: Dict[str, float] = {}
        try:
            policy_payload = json.loads(
                matcher_policy_path.read_text(encoding="utf-8")
            )
            for band in policy_payload.get("probability_bands") or []:
                if band.get("id") is not None:
                    band_caps[str(band["id"])] = float(band.get("cap", 1.0))
        except (OSError, json.JSONDecodeError):
            band_caps = {}
        result = _simulate_decision_backtest(
            simulate_decisions,
            ledger_labels,
            payout=payout,
            base_stake=float(settings.execution.stake),
            stake_mode=str(args.stake_mode),
            max_multiplier=float(args.max_multiplier),
            stake_step=float(getattr(settings.execution.dynamic_stake, "stake_step", 0.01) or 0.01),
            band_caps=band_caps,
        )
        if args.output:
            out_path = Path(args.output)
            if not out_path.is_absolute():
                out_path = Path(ROOT) / out_path
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        if args.json:
            print(json.dumps(result, indent=2, sort_keys=True))
        else:
            wr = result.get("win_rate")
            wr_text = "n/a" if wr is None else f"{float(wr) * 100:.1f}%"
            print(f"# Manual backtest - run {run['run_id']} ({source}, {args.stake_mode})")
            print(
                f"trades={result['trades']} wins={result['wins']} losses={result['losses']} "
                f"win_rate={wr_text} "
                f"pnl={result['pnl']:+.2f} max_dd={result['max_drawdown']:+.2f} "
                f"max_losing_streak={result['max_losing_streak']}"
            )
        return 0

    if args.command == "dataset":
        decisions, labels = _load_journal(settings, run)
        if args.asset:
            decisions = [row for row in decisions if str(row.get("asset")) == args.asset]
        if not decisions:
            print("no decision journal rows", file=sys.stderr)
            return 2
        output_rows = _dataset_rows(decisions, rows, data["labels"])
        output_path = (
            Path(args.output)
            if args.output
            else Path("data/event_datasets/manual") / str(run["run_id"]) / "manual_decisions.jsonl"
        )
        if not output_path.is_absolute():
            output_path = Path(ROOT) / output_path
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with output_path.open("w", encoding="utf-8") as handle:
            for row in output_rows:
                handle.write(json.dumps(row, sort_keys=True, default=str) + "\n")
        print(f"manual dataset written: {output_path} rows={len(output_rows)}")
        return 0

    # walk
    filtered = []
    for index, row in enumerate(rows):
        if args.asset and str(row.get("asset")) != args.asset:
            continue
        if args.admitted and not row.get("admitted"):
            continue
        offset = int(offsets.get(str(row.get("asset")), default_offset))
        ts = float(row.get("timestamp") or 0.0)
        day = args.date or _local_time(ts, offset)[:10]
        t_from = _parse_time_filter(args.time_from, day, offset)
        t_to = _parse_time_filter(args.time_to, day, offset)
        if t_from is not None and ts < t_from:
            continue
        if t_to is not None and ts > t_to:
            continue
        filtered.append((index, row, offset))
    if args.limit and args.limit > 0:
        filtered = filtered[: args.limit]
    if args.json:
        payload = []
        for index, row, offset in filtered:
            payload.append(
                {
                    "index": index + 1,
                    "candidate": row,
                    "label": data["labels"].get(str(row.get("candidate_id"))),
                    **({"outcome": _outcome_for(row, data)} if args.reveal else {}),
                }
            )
        print(json.dumps({"run_id": run["run_id"], "candidates": payload}, indent=2, sort_keys=True))
        return 0
    print(f"# Manual walk — run {run['run_id']} ({args.mode or run['mode']})")
    print(f"Candidates shown: {len(filtered)}")
    for index, row, offset in filtered:
        print()
        print(f"## {index + 1}. {row.get('candidate_id')}")
        print(_candidate_header(row, offset))
        card = row.get("context_card")
        if card is not None:
            text = (
                render_context_card_markdown(card)
                if args.format == "md"
                else render_context_card_text(card)
            )
            print(text)
        else:
            print("_No context card recorded (legacy ledger row)._")
        if args.reveal:
            print(f"Outcome: {_outcome_for(row, data)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
