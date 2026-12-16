"""Offline manual walking of event-driven candidates and context cards.

Read-only: reads candidate ledgers, labels, trades, and settings; never opens
the bridge or places orders.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from engines.signal.event_driven.context_card import (
    render_context_card_markdown,
    render_context_card_text,
)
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


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools manual",
        description="Read-only manual walk of event-driven candidates and context cards.",
    )
    parser.add_argument("--settings", default="settings.json")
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
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    args = _parser().parse_args(list(argv) if argv is not None else None)
    try:
        settings = load_settings(args.settings, repo_root=ROOT)
        run = _resolve_run(settings, args.run, args.mode)
        data = _load_run(settings, run)
    except (SettingsError, OSError, ValueError) as exc:
        print(f"manual: {exc}", file=sys.stderr)
        return 2
    rows: List[dict] = data["rows"]
    offsets = _asset_offsets(settings)
    default_offset = int(next(iter(offsets.values()))) if offsets else 0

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
