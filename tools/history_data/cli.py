"""Command line for the history tool.

Two commands:

    history_data harvest   scroll the chart, press Ctrl+C, get data
    history_data status    what is stored
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
from pathlib import Path
from typing import Iterable, Optional

from settings import SettingsError, load_settings

from .capture import (
    DEFAULT_CAPTURE_HOST,
    DEFAULT_CAPTURE_PORT,
    CaptureWriter,
    new_session_id,
    serve_capture,
)
from .harvest import DEFAULT_SYMBOL, harvest_session
from .dates import resolve_range
from .storage import describe

ROOT = Path(__file__).resolve().parents[2]
LOGGER = logging.getLogger("iqoption_bot.history_data")

STATUS_INTERVAL_SECONDS = 5.0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools history_data",
        description=(
            "Collect IQ Option history by scrolling the chart, then store it as "
            "candles and derived ticks."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    harvest = sub.add_parser(
        "harvest",
        help="listen while you scroll, then store everything on Ctrl+C",
    )
    harvest.add_argument("--settings", default="settings.json")
    harvest.add_argument(
        "--session",
        default=None,
        help="re-parse an existing capture instead of listening",
    )
    harvest.add_argument("--symbol", default=None, help="asset symbol for naming")
    harvest.add_argument(
        "--from",
        dest="from_text",
        default=None,
        help="start: date, date-time, epoch, or a name (yesterday, friday-close, "
        "weekend, asia, 12h)",
    )
    harvest.add_argument(
        "--to",
        dest="to_text",
        default=None,
        help="end: date, date-time, epoch, or a name (now, today, london)",
    )
    harvest.add_argument(
        "--last",
        dest="last_text",
        default=None,
        help="look back a duration instead of --from/--to, e.g. 12h or 2d",
    )
    harvest.add_argument("--host", default=DEFAULT_CAPTURE_HOST)
    harvest.add_argument("--port", type=int, default=DEFAULT_CAPTURE_PORT)
    harvest.add_argument("--no-derive", action="store_true", help="skip derived ticks")
    harvest.add_argument(
        "--no-validate", action="store_true", help="skip the 5s->60s rollup check"
    )

    status = sub.add_parser("status", help="show stored candles and derived rows")
    status.add_argument("--settings", default="settings.json")

    return parser


def _capture_root(settings) -> Path:
    return settings.storage.data_root / "capture"


def _resolve_session(settings, value: str) -> Path:
    candidate = Path(value)
    if candidate.is_file():
        return candidate
    if candidate.is_dir() and (candidate / "frames.jsonl").is_file():
        return candidate / "frames.jsonl"
    frames = _capture_root(settings) / value / "frames.jsonl"
    if frames.is_file():
        return frames
    raise FileNotFoundError(f"no capture session matching {value!r}")


async def _listen(host: str, port: int, writer: CaptureWriter) -> None:
    server = asyncio.create_task(serve_capture(host, port, writer))
    try:
        while not server.done():
            await asyncio.sleep(STATUS_INTERVAL_SECONDS)
            if server.done():
                break
            print(
                f"  frames={writer.frames} candles={writer.candles}",
                flush=True,
            )
        exception = server.exception()
        if exception is not None:
            raise exception
    finally:
        server.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await server


def _record_session(settings, args) -> Optional[Path]:
    writer = CaptureWriter(root=_capture_root(settings), session_id=new_session_id())
    print(f"capture  : {writer.directory}")
    print(
        "Now scroll the IQ Option chart left. "
        "Press Ctrl+C when you have gone far enough."
    )
    try:
        asyncio.run(_listen(args.host, args.port, writer))
    except KeyboardInterrupt:
        print("")
        print(f"stopped  : frames={writer.frames} candles={writer.candles}")
    except OSError as exc:
        LOGGER.error(
            "cannot bind %s:%s (%s); another process is using the capture port",
            args.host,
            args.port,
            exc,
        )
        writer.close()
        return None
    finally:
        writer.close()
    return writer.path


def _harvest(args: argparse.Namespace) -> int:
    settings = load_settings(args.settings, repo_root=ROOT)
    root = settings.storage.history_root
    symbol = args.symbol or settings.asset.symbol or DEFAULT_SYMBOL

    window = None
    if args.from_text or args.to_text or args.last_text:
        try:
            window = resolve_range(
                from_text=args.from_text,
                to_text=args.to_text,
                last_text=args.last_text,
            )
        except ValueError as exc:
            LOGGER.error("%s", exc)
            return 2

    if args.session:
        try:
            path = _resolve_session(settings, args.session)
        except FileNotFoundError as exc:
            LOGGER.error("%s", exc)
            return 2
    else:
        path = _record_session(settings, args)
        if path is None:
            return 2

    report = harvest_session(
        path,
        root,
        symbol=symbol,
        derive=not args.no_derive,
        validate=not args.no_validate,
        window=window,
    )
    for line in report.describe():
        print(line)
    return 0 if report.candles else 1


def _status(args: argparse.Namespace) -> int:
    settings = load_settings(args.settings, repo_root=ROOT)
    for line in describe(settings.storage.history_root):
        print(line)
    return 0


HANDLERS = {
    "harvest": _harvest,
    "status": _status,
}


def main(argv: Optional[Iterable[str]] = None) -> int:
    args_list = list(argv) if argv is not None else None
    parser = _build_parser()
    args = parser.parse_args(args_list)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    handler = HANDLERS.get(args.command)
    if handler is None:
        parser.print_help()
        return 2

    try:
        return handler(args)
    except SettingsError as exc:
        LOGGER.error("settings error: %s", exc)
        return 2
    except ValueError as exc:
        LOGGER.error("%s", exc)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
