"""Reconstruct one recorded trade or candidate from asset + local time."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Sequence

from engines.research.trade_reconstruction import (
    DEFAULT_CONTEXT_MINUTES,
    DEFAULT_POST_SECONDS,
    DEFAULT_TICK_WALK_SECONDS,
    DEFAULT_WINDOW_SECONDS,
    ReconstructionError,
    ResearchEnvironment,
    canonical_asset,
    render_markdown,
    render_text,
    reconstruct,
    zone_label,
)
from settings import SettingsError, load_settings

ROOT = Path(__file__).resolve().parents[2]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools eval_trade",
        description=(
            "Reconstruct a recorded trade or candidate and explain the signal, "
            "model, execution, tick walk, and nearby candidates. Read-only and offline."
        ),
    )
    parser.add_argument("--asset", required=True, help="asset symbol, broker name, or active_id")
    parser.add_argument(
        "--time",
        required=True,
        help="local time (asset schedule timezone by default), e.g. '2026-12-15 10:56' or '10:56'",
    )
    parser.add_argument("--settings", default="settings.json", help="settings file for paths and asset timezone")
    parser.add_argument("--candidate", action="store_true", help="explain the candidate at this time, even if untraded")
    parser.add_argument("--window", type=float, default=DEFAULT_WINDOW_SECONDS, help="match window in seconds (default 60)")
    parser.add_argument(
        "--tick-walk-seconds",
        type=int,
        default=DEFAULT_TICK_WALK_SECONDS,
        help="tick walk lookback before the trigger (default 180)",
    )
    parser.add_argument(
        "--context-minutes",
        type=int,
        default=DEFAULT_CONTEXT_MINUTES,
        help="trend lookback horizon in minutes (default 15)",
    )
    parser.add_argument(
        "--post-seconds",
        type=int,
        default=DEFAULT_POST_SECONDS,
        help="post-expiry follow-through window in seconds (default 300)",
    )
    parser.add_argument("--tz", type=float, default=None, help="override timezone offset hours for naive --time")
    parser.add_argument("--utc", action="store_true", help="interpret naive --time as UTC")
    parser.add_argument("--run", default=None, help="restrict to one run id")
    parser.add_argument("--mode", choices=("live", "demo", "paper"), default=None, help="restrict to a run mode")
    parser.add_argument("--trade-id", default=None, help="exact trade id")
    parser.add_argument("--compare", action="store_true", help="compare against historical eval artifacts")
    parser.add_argument("--no-history", action="store_true", help="skip historical analog scans")
    parser.add_argument("--format", choices=("text", "md", "json"), default="text")
    parser.add_argument("--json", action="store_true", help="print JSON")
    parser.add_argument("--md", action="store_true", help="print Markdown")
    parser.add_argument("--write", action="store_true", help="write report.md and report.json under data/research/trades")
    parser.add_argument("--output-dir", default=None, help="directory for --write (default data/research/trades)")
    return parser


def _environment(settings, asset_input: str) -> ResearchEnvironment:
    symbol_hint = None
    offset_hint = None
    active_id_hint = None
    token = canonical_asset(asset_input)
    for lane in settings.lanes:
        symbol = canonical_asset(lane.symbol)
        lane_active = str(lane.asset.active_id) if lane.asset.active_id is not None else ""
        if symbol == token or (lane_active and lane_active == str(asset_input).strip()):
            symbol_hint = lane.symbol
            active_id_hint = lane.asset.active_id
            if lane.asset.schedule is not None:
                offset_hint = int(lane.asset.schedule.offset_minutes)
            break
    return ResearchEnvironment(
        repo_root=ROOT,
        data_root=settings.storage.data_root,
        run_root=settings.storage.run_root,
        ledger_root=settings.storage.ledger_root,
        tick_root=settings.storage.tick_root,
        datasets_root=settings.storage.datasets_root,
        symbol_hint=symbol_hint,
        offset_minutes_hint=offset_hint,
        active_id_hint=active_id_hint,
    )


def _write_outputs(result, output_dir: Optional[str], env: ResearchEnvironment) -> dict[str, Path]:
    verdict = result.get("verdict") or {}
    query = result.get("query") or {}
    asset = str(verdict.get("asset") or query.get("asset") or "asset")
    entry_time = verdict.get("entry_time") or query.get("requested_time") or 0.0
    offset_minutes = int(query.get("timezone_offset_minutes") or 0)
    zone = timezone(timedelta(minutes=offset_minutes))
    local = datetime.fromtimestamp(float(entry_time), tz=zone)
    day = local.strftime("%Y-%m-%d")
    stamp = local.strftime("%Y%m%dT%H%M%SZ")
    tag = verdict.get("option_id") or verdict.get("candidate_id") or "trade"
    tag = str(tag).replace("/", "_").replace("\\", "_").replace(":", "_")
    if output_dir:
        base = Path(output_dir)
    else:
        base = Path(env.data_root) / "research" / "trades" / asset / day
    base.mkdir(parents=True, exist_ok=True)
    stem = f"{local.strftime('%H%M%S')}-{verdict.get('side') or 'trade'}-{tag}"
    md_path = base / f"{stem}.md"
    json_path = base / f"{stem}.json"
    md_path.write_text(render_markdown(result), encoding="utf-8")
    json_path.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {"markdown": md_path, "json": json_path}


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    args = _parser().parse_args(list(argv) if argv is not None else None)
    try:
        settings = load_settings(args.settings, repo_root=ROOT)
    except SettingsError as exc:
        print(f"settings error: {exc}", file=sys.stderr)
        return 2
    env = _environment(settings, args.asset)
    try:
        result = reconstruct(
            env,
            args.asset,
            args.time,
            candidate_only=bool(args.candidate),
            window=float(args.window),
            tick_walk_seconds=int(args.tick_walk_seconds),
            context_minutes=int(args.context_minutes),
            post_seconds=int(args.post_seconds),
            tz_offset_minutes=args.tz,
            use_utc=bool(args.utc),
            mode=args.mode,
            run_id=args.run,
            trade_id=args.trade_id,
            compare=bool(args.compare and not args.no_history),
        )
    except ReconstructionError as exc:
        print(f"eval_trade: {exc}", file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError) as exc:
        print(f"eval_trade: failed to reconstruct: {exc}", file=sys.stderr)
        return 2

    output_format = args.format
    if args.json:
        output_format = "json"
    elif args.md:
        output_format = "md"
    if output_format == "json":
        output = json.dumps(result, indent=2, sort_keys=True)
    elif output_format == "md":
        output = render_markdown(result).rstrip("\n")
    else:
        output = render_text(result)
    print(output)

    if args.write:
        try:
            paths = _write_outputs(result, args.output_dir, env)
        except OSError as exc:
            print(f"eval_trade: could not write output: {exc}", file=sys.stderr)
            return 2
        for kind, path in paths.items():
            print(f"eval_trade: wrote {kind} {path}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
