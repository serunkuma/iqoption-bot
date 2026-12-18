"""CLI for historical multi-lane label repair."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional, Sequence

from settings import SettingsError, load_settings

from .repair import repair_all, summarize_text

ROOT = Path(__file__).resolve().parents[2]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools labels [repair]",
        description="Rebuild historical multi-lane labels from data/ticks/{asset}",
    )
    parser.add_argument(
        "action",
        nargs="?",
        default="repair",
        choices=("repair",),
        help="action to run (default: repair)",
    )
    parser.add_argument(
        "--apply", action="store_true", help="write repaired labels (default dry-run)"
    )
    parser.add_argument(
        "--force", action="store_true", help="redo runs already marked repaired"
    )
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--mode", default=None)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--max-tick-delay", type=float, default=2.0)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        settings = load_settings("settings.json", repo_root=ROOT)
    except SettingsError as exc:
        print(f"settings error: {exc}", file=sys.stderr)
        return 2
    storage = settings.storage
    summary = repair_all(
        ledger_root=getattr(storage, "ledger_root", Path("data/event_ledger")),
        decision_root=getattr(storage, "decision_root", Path("data/decisions")),
        tick_root=storage.tick_root,
        run_root=storage.run_root,
        apply=bool(getattr(args, "apply", False)),
        force=bool(getattr(args, "force", False)),
        run_id=getattr(args, "run_id", None),
        mode=getattr(args, "mode", None),
        max_tick_delay_seconds=float(getattr(args, "max_tick_delay", 2.0)),
    )
    if getattr(args, "json", False):
        print(json.dumps(summary, indent=2, sort_keys=True, default=str))
    else:
        print(summarize_text(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
