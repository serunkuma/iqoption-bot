"""Command line for the data-history tool."""

from __future__ import annotations

import argparse
import asyncio
import logging
from pathlib import Path
from typing import Iterable, Optional

from engines.storage.dataset import DatasetError, read_status
from settings import SettingsError, load_settings

from .collector import run_capture
from .models import (
    DEFAULT_FLUSH_ROWS,
    DEFAULT_FLUSH_SECONDS,
    DEFAULT_STATUS_SECONDS,
    CaptureConfig,
    new_capture_id,
    resolve_active_id,
)

ROOT = Path(__file__).resolve().parents[2]
LOGGER = logging.getLogger("iqoption_bot.history_data")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools history_data",
        description="Capture and inspect IQ Option tick data under data/history.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    record = sub.add_parser("record", help="capture live ticks to CSV parts")
    record.add_argument("--settings", default="settings.json")
    record.add_argument(
        "--active-id",
        default=None,
        help="override asset.active_id from settings.json",
    )
    record.add_argument("--flush-rows", type=int, default=DEFAULT_FLUSH_ROWS)
    record.add_argument("--flush-seconds", type=float, default=DEFAULT_FLUSH_SECONDS)
    record.add_argument("--status-seconds", type=float, default=DEFAULT_STATUS_SECONDS)

    status = sub.add_parser("status", help="summarise captured data")
    status.add_argument("--settings", default="settings.json")

    return parser


def _record(args: argparse.Namespace) -> int:
    settings = load_settings(args.settings, repo_root=ROOT)
    asset = settings.asset.pocket_asset
    active_id = resolve_active_id(settings, args.active_id)

    config = CaptureConfig(
        settings=settings,
        asset=asset,
        active_id=active_id,
        history_root=settings.storage.history_root,
        run_id=new_capture_id(asset),
        flush_rows=args.flush_rows,
        flush_seconds=args.flush_seconds,
        status_seconds=args.status_seconds,
    )

    LOGGER.info(
        "[START] capture run=%s asset=%s active_id=%s root=%s receiver=%s:%s",
        config.run_id,
        config.asset,
        config.active_id,
        config.history_root,
        config.receiver_host,
        config.receiver_port,
    )
    LOGGER.info(
        "Waiting for the extension on ws://%s:%s (Ctrl+C to stop)",
        config.receiver_host,
        config.receiver_port,
    )

    try:
        counters = asyncio.run(run_capture(config))
    except KeyboardInterrupt:
        LOGGER.info("[STOP] capture interrupted")
        for line in read_status(config.history_root).describe():
            LOGGER.info("  %s", line)
        return 0
    except DatasetError as exc:
        LOGGER.error("capture error: %s", exc)
        return 2

    LOGGER.info(
        "[STOP] frames=%s accepted=%s duplicates=%s",
        counters.get("frames", 0),
        counters.get("accepted", 0),
        counters.get("duplicates", 0),
    )
    for line in read_status(config.history_root).describe():
        LOGGER.info("  %s", line)
    return 0


def _status(args: argparse.Namespace) -> int:
    settings = load_settings(args.settings, repo_root=ROOT)
    root = settings.storage.history_root
    print(f"history root : {root}")
    for line in read_status(root).describe():
        print(line)
    return 0


def main(argv: Optional[Iterable[str]] = None) -> int:
    args_list = list(argv) if argv is not None else None
    parser = _build_parser()
    args = parser.parse_args(args_list)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    try:
        if args.command == "record":
            return _record(args)
        if args.command == "status":
            return _status(args)
    except SettingsError as exc:
        LOGGER.error("settings error: %s", exc)
        return 2

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
