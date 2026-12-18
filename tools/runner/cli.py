"""Runner lifecycle commands: list active runners and request graceful stop."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from engines.runtime.runner_control import (
    list_active_runners,
    request_stop,
    stop_paths,
)
from settings import SettingsError, load_settings

ROOT = Path(__file__).resolve().parents[2]


def _load_settings(account: Optional[str] = None):
    if account is None:
        return load_settings("settings.json", repo_root=ROOT)
    return load_settings("settings.json", account=account, repo_root=ROOT)


def _status(args) -> int:
    settings = _load_settings()
    runners = list_active_runners(settings)
    if args.json:
        print(json.dumps({"runners": runners}, indent=2, sort_keys=True, default=str))
        return 0
    if not runners:
        print("no active runners")
        return 0
    print(
        f"{'ACCOUNT':<14} {'PORT':<6} {'PID':<8} {'STATUS':<10} "
        f"{'AGE':>6}  {'LANE_SET':<12} LANES  RUN_ID"
    )
    for row in runners:
        age = row.get("age_seconds")
        age_text = f"{float(age):.0f}s" if isinstance(age, (int, float)) else "-"
        status = str(row.get("status") or "-")
        if row.get("stale"):
            status = f"{status}*"
        lanes = row.get("lanes") or []
        lane_set = str(
            row.get("lane_set")
            or (
                f"inline:{len(lanes)}"
                if row.get("lane_selection_source") == "inline"
                else "catalog"
            )
        )
        print(
            f"{str(row.get('account') or '-'):<14} "
            f"{int(row.get('port') or 0):<6} "
            f"{int(row.get('pid') or 0):<8} "
            f"{status:<10} {age_text:>6}  {lane_set:<12} "
            f"{len(lanes):<5} {row.get('run_id') or '-'}"
        )
    if any(row.get("stale") for row in runners):
        print("* stale heartbeat (>30s)")
    return 0


def _stop(args) -> int:
    if args.all:
        settings = _load_settings()
        path = request_stop(settings, None)
        if args.json:
            print(json.dumps({"scope": "global", "marker": str(path)}, indent=2))
        else:
            print(f"global stop requested: {path}")
        return 0
    if not args.account:
        print("runner stop requires an account or --all", file=sys.stderr)
        return 2
    try:
        settings = _load_settings(args.account)
    except SettingsError as exc:
        print(f"runner: {exc}", file=sys.stderr)
        return 2
    active = [
        row
        for row in list_active_runners(settings)
        if str(row.get("account") or "") == args.account
    ]
    if not active:
        print(
            f"no active runner registered for {args.account}; nothing to stop",
            file=sys.stderr,
        )
        return 1
    path = request_stop(settings, args.account)
    payload = {
        "account": args.account,
        "marker": str(path),
        "runners": [
            {
                "pid": row.get("pid"),
                "port": row.get("port"),
                "run_id": row.get("run_id"),
                "lane_set": row.get("lane_set"),
                "excluded_lanes": list(row.get("excluded_lanes") or []),
                "lanes": list(row.get("lanes") or []),
                "stale": bool(row.get("stale")),
            }
            for row in active
        ],
        "count": len(active),
        "pid": active[0].get("pid"),
        "port": active[0].get("port"),
        "run_id": active[0].get("run_id"),
        "stale": bool(active[0].get("stale")),
    }
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        summary = ", ".join(
            f"pid={row.get('pid')} run={row.get('run_id')}" for row in active
        )
        print(
            f"stop requested for {args.account} ({len(active)} runner(s): "
            f"{summary}); marker={path}"
        )
        if any(row.get("stale") for row in active):
            print("warning: a registry heartbeat is stale; the process may already be gone")
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools runner",
        description="Inspect registered runners and request a graceful stop.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    status = sub.add_parser("status", help="List active runner registry entries")
    status.add_argument("--json", action="store_true")
    stop = sub.add_parser("stop", help="Request graceful shutdown of a runner")
    stop.add_argument("account", nargs="?")
    stop.add_argument("--all", action="store_true", help="Write the global STOP marker")
    stop.add_argument("--json", action="store_true")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parser().parse_args(list(argv) if argv is not None else None)
    if args.command == "status":
        return _status(args)
    if args.command == "stop":
        return _stop(args)
    return 2
