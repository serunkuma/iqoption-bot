"""IQ Option Bot tools hub.

Every user-facing operation that is not the live trading lane lives here::

    python -m tools history_data harvest demo
    python -m tools history_data status
    python -m tools trade balance live1

``runner.py`` remains the entry point for trading (``runner.py <account>``).
Tools are small, single-purpose packages with their own ``cli.py`` and
``README.md``; account state is a positional argument where needed.
"""

from __future__ import annotations

import importlib
import sys
from typing import Sequence

COMMANDS: dict[str, str] = {
    "bridge": "tools.bridge.cli",
    "eval_trade": "tools.eval_trade.cli",
    "history_data": "tools.history_data.cli",
    "labels": "tools.labels.cli",
    "manual": "tools.manual.cli",
    "martingale": "tools.martingale.cli",
    "playbook": "tools.playbook.cli",
    "playbook_v3": "tools.playbook_v3.cli",
    "playbook_v4": "tools.playbook_v4.cli",
    "report": "tools.report.cli",
    "runner": "tools.runner.cli",
    "signal": "tools.signal.cli",
    "signal_v6": "tools.signal_v6.cli",
    "trade": "tools.trade.cli",
}

DESCRIPTIONS: dict[str, str] = {
    "bridge": "Start, inspect, and stop per-account bridge daemons",
    "eval_trade": "Reconstruct a recorded trade or candidate from asset + time",
    "history_data": "Capture and inspect tick data under data/history",
    "labels": "Repair historical multi-lane labels from the tick store",
    "manual": "Walk candidates and context cards manually (read-only)",
    "martingale": "Calculate and configure payout-aware martingale ladders",
    "playbook": "Create, calibrate, validate and freeze versioned playbooks",
    "playbook_v3": "Build V6 event dataset and v3 outcome-derived playbook/scorecard",
    "playbook_v4": "Build, verify, explain and replay the v4 price-only playbook/scorecard",
    "report": "Summarise a run and reconcile it with the broker journal",
    "runner": "Inspect active runners and request graceful shutdown",
    "signal": "Build bars-only signal reports and inspect the rule gate",
    "signal_v6": "Build/evaluate native v6 trained datasets and packages on v4 candidates",
    "trade": "Place and inspect Blitz orders on a named account",
}


def usage() -> str:
    lines = ["usage: python -m tools <command> [args]", "", "commands:"]
    width = max(len(name) for name in COMMANDS)
    for name in sorted(COMMANDS):
        lines.append(f"  {name:<{width}}  {DESCRIPTIONS.get(name, '')}")
    lines.append("")
    lines.append("run `python -m tools <command> --help` for details")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)

    if not args or args[0] in ("-h", "--help", "help"):
        print(usage())
        return 0 if args else 2

    command = args[0]
    module_name = COMMANDS.get(command)
    if module_name is None:
        print(f"unknown command: {command}", file=sys.stderr)
        print(usage(), file=sys.stderr)
        return 2

    module = importlib.import_module(module_name)
    entry = getattr(module, "main", None)
    if entry is None:
        print(f"tools/{command} has no main()", file=sys.stderr)
        return 2
    return int(entry(args[1:]))


if __name__ == "__main__":
    raise SystemExit(main())
