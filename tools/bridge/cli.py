"""Manage the per-account bridge daemon processes."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Optional, Sequence

from engines.runtime.daemon_service import (
    ensure_daemon,
    list_daemons,
    stop_daemons,
)
from settings import SettingsError, load_settings

ROOT = Path(__file__).resolve().parents[2]
SETTINGS_FILE = "settings.json"
TEST_SETTINGS_FILE = "settings.test.json"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools bridge",
        description="Inspect, start, and stop IQ Option bridge daemons.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    status = sub.add_parser("status", help="List bridge daemon processes")
    status.add_argument("--test", action="store_true")
    status.add_argument("--json", action="store_true")
    start = sub.add_parser("start", help="Start the account's bridge daemon")
    start.add_argument("account")
    start.add_argument("--test", action="store_true")
    start.add_argument("--json", action="store_true")
    stop = sub.add_parser("stop", help="Stop bridge daemon(s)")
    stop.add_argument("account", nargs="?")
    stop.add_argument("--test", action="store_true")
    stop.add_argument("--json", action="store_true")
    return parser


def _load(account: Optional[str] = None, *, test: bool = False):
    path = TEST_SETTINGS_FILE if test else SETTINGS_FILE
    return load_settings(path, account=account, repo_root=ROOT)


def _status(args: argparse.Namespace) -> int:
    settings = _load(None, test=args.test)
    rows = list_daemons(settings)
    if args.json:
        print(json.dumps({"daemons": rows}, indent=2, sort_keys=True, default=str))
        return 0
    if not rows:
        print("no bridge daemons")
        return 0
    print(
        f"{'ACCOUNT':<14} {'PORT':<6} {'PID':<8} {'STATUS':<10} "
        f"{'RUNS':>5} {'AGE':>6}  COLLECTION"
    )
    for row in rows:
        age = row.get("age_seconds")
        age_text = f"{float(age):.0f}s" if isinstance(age, (int, float)) else "-"
        status = str(row.get("status") or "-")
        if row.get("stale"):
            status = f"{status}*"
        collection = row.get("collection") or {}
        written = collection.get("written") if isinstance(collection, dict) else None
        print(
            f"{str(row.get('account') or '-'):<14} "
            f"{int(row.get('port') or 0):<6} "
            f"{int(row.get('pid') or 0):<8} "
            f"{status:<10} "
            f"{int(row.get('runner_count') or 0):>5} "
            f"{age_text:>6}  written={written if written is not None else '-'}"
        )
    if any(row.get("stale") for row in rows):
        print("* stale daemon heartbeat")
    return 0


def _start(args: argparse.Namespace) -> int:
    try:
        settings = _load(args.account, test=args.test)
    except SettingsError as exc:
        print(f"bridge: {exc}", file=sys.stderr)
        return 2
    try:
        row = ensure_daemon(settings)
    except (SettingsError, RuntimeError, OSError) as exc:
        print(f"bridge start failed: {exc}", file=sys.stderr)
        return 1
    payload = {
        "account": row.get("account"),
        "port": row.get("port"),
        "pid": row.get("pid"),
        "status": row.get("status"),
    }
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    else:
        print(
            f"bridge daemon ready for {row.get('account')} "
            f"(port={row.get('port')} pid={row.get('pid')})"
        )
    return 0


def _stop(args: argparse.Namespace) -> int:
    try:
        settings = _load(args.account, test=args.test)
    except SettingsError as exc:
        print(f"bridge: {exc}", file=sys.stderr)
        return 2
    rows = [
        row
        for row in list_daemons(settings)
        if args.account is None or str(row.get("account") or "") == args.account
    ]
    if not rows:
        if args.json:
            print(json.dumps({"stopped": []}, indent=2))
        else:
            print("no bridge daemon running")
        return 0
    stopped = stop_daemons(settings, account=args.account)
    if args.json:
        print(json.dumps({"stopped": stopped}, indent=2, sort_keys=True, default=str))
    else:
        for row in stopped:
            state = "stopped" if row.get("stopped") else "stop requested"
            print(
                f"bridge daemon {state} for {row.get('account')} "
                f"(port={row.get('port')} pid={row.get('pid')})"
            )
    return 0 if all(row.get("stopped") for row in stopped) else 1


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parser().parse_args(list(argv) if argv is not None else None)
    if args.command == "status":
        return _status(args)
    if args.command == "start":
        return _start(args)
    if args.command == "stop":
        return _stop(args)
    return 2
