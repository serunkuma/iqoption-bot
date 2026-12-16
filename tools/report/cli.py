"""Render a run report and reconcile it with the broker journal."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Iterable, Optional, Sequence

from engines.reporting.run_report import build_report, write_report
from settings import SettingsError, load_settings

ROOT = Path(__file__).resolve().parents[2]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools report",
        description="Summarise a run and reconcile it with the broker order journal.",
    )
    parser.add_argument(
        "--run",
        default="latest",
        help="run id, or 'latest' (default)",
    )
    parser.add_argument(
        "--list", action="store_true", help="list runs instead of rendering one"
    )
    parser.add_argument("--limit", type=int, default=20, help="runs to list")
    parser.add_argument(
        "--broker-journal",
        default=None,
        help="override the broker journal path (default data/trade/orders.jsonl)",
    )
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="print the report as JSON")
    output.add_argument(
        "--html", action="store_true", help="print the report as HTML"
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="write report.json/report.md/report.html into the run directory",
    )
    return parser


def _runs(settings, limit: int) -> list[Path]:
    root = settings.storage.run_root
    if not root.is_dir():
        return []
    found = [path for path in root.iterdir() if path.is_dir()]
    found.sort(key=lambda path: path.name, reverse=True)
    return found[: max(1, limit)]


def _resolve_run(settings, value: str) -> Path:
    root = settings.storage.run_root
    if value == "latest":
        candidates = _runs(settings, 1)
        if not candidates:
            raise SystemExit(f"no runs under {root}")
        return candidates[0]
    path = root / value
    if not path.is_dir():
        raise SystemExit(f"run not found: {value} (looked under {root})")
    return path


def _list(settings, limit: int) -> int:
    runs = _runs(settings, limit)
    if not runs:
        print(f"no runs under {settings.storage.run_root}")
        return 1
    print(f"{'run':<44} {'mode':<6} {'trades':>6} {'win':>7} {'net':>9}")
    for path in runs:
        report = build_report(path)
        win = "n/a" if report.win_rate is None else f"{report.win_rate * 100:.2f}%"
        print(
            f"{report.run_id:<44} {report.mode or '-':<6} "
            f"{report.trades_total:>6} {win:>7} {report.net:>+9.4f}"
        )
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parser().parse_args(list(argv) if argv is not None else None)
    try:
        settings = load_settings("settings.json", repo_root=ROOT)
    except SettingsError as exc:
        print(f"settings error: {exc}")
        return 2
    if args.list:
        return _list(settings, args.limit)

    run_dir = _resolve_run(settings, args.run)
    mode = settings.mode
    run_payload = {}
    run_path = run_dir / "run.json"
    if run_path.is_file():
        try:
            run_payload = json.loads(run_path.read_text(encoding="utf-8"))
            mode = str(run_payload.get("mode") or mode)
        except (OSError, json.JSONDecodeError):
            run_payload = {}
    journal_value = args.broker_journal
    if not journal_value:
        recorded = (run_payload.get("execution") or {}).get("broker_journal")
        journal_value = recorded or (
            settings.storage.data_root / "trade" / "orders.jsonl"
        )
    journal = Path(journal_value)
    report = build_report(
        run_dir,
        broker_journal=journal,
        ledger_dir=settings.storage.ledger_root / mode / run_dir.name,
    )

    if args.write:
        paths = write_report(
            run_dir,
            report,
            markdown=settings.reporting.markdown,
            html_report=settings.reporting.html,
        )
        for name, path in paths.items():
            print(f"{name:<8}: {path}")
        return 0
    if args.json:
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
        return 0
    if args.html:
        print(report.render_html())
        return 0
    print(report.render_markdown(), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
