"""Command line for the data-history tool."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from pathlib import Path
from typing import Iterable, Optional

import websockets
from websockets.exceptions import WebSocketException

from engines.market.assets import AssetRegistry, default_registry_path
from engines.storage.dataset import DatasetError, read_status
from settings import Settings, SettingsError, load_settings

from .capture import (
    CAPTURE_SOURCE,
    DEFAULT_CAPTURE_HOST,
    DEFAULT_CAPTURE_PORT,
    MARKER_SOURCE,
    CaptureWriter,
    new_session_id,
    serve_capture,
)
from .catalogue import (
    best_catalogue,
    find_catalogues,
    pin_active_id,
    registry_from,
    write_registry,
)
from .collector import run_capture
from .dates import (
    DEFAULT_MAX_DAYS,
    build_window,
    format_duration,
    format_utc,
    plan_chunks,
    resolve_range,
)
from .fetcher import (
    FakeHistorySource,
    HistorySource,
    ProtocolUnknown,
    fetch_range,
    probe_retention,
)
from .models import (
    DEFAULT_FLUSH_ROWS,
    DEFAULT_FLUSH_SECONDS,
    DEFAULT_MAX_PAGES,
    DEFAULT_PACE_SECONDS,
    DEFAULT_PAGE_SIZE,
    DEFAULT_STATUS_SECONDS,
    DEFAULT_TIMEOUT_SECONDS,
    CaptureConfig,
    new_capture_id,
    resolve_expected_active_id,
)
from .probe import (
    DEFAULT_MAX_FRAMES,
    DEFAULT_SECONDS,
    DEFAULT_URL as DEFAULT_HANDSHAKE_URL,
    probe as handshake_probe,
    summarize as summarize_handshake,
)
from .review import analyze, latest_session, load_session, render_markdown
from .storage import (
    checkpoint_path,
    describe_history,
    load_checkpoint,
    merge_history_files,
    range_path,
    save_checkpoint,
    session_manifest_path,
    split_history_by_day,
    write_history_csv,
    write_session_manifest,
)

ROOT = Path(__file__).resolve().parents[2]
LOGGER = logging.getLogger("iqoption_bot.history_data")


def _asset(settings: Settings, value: Optional[str]) -> str:
    return str(value or settings.asset.symbol).strip()


def _history_root(settings: Settings) -> Path:
    return settings.storage.history_root


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools history_data",
        description="Capture and fetch IQ Option tick and history data.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # -- live capture ------------------------------------------------------
    record = sub.add_parser("record", help="capture live ticks to CSV parts")
    record.add_argument("--settings", default="settings.json")
    record.add_argument("--active-id", default=None)
    record.add_argument("--flush-rows", type=int, default=DEFAULT_FLUSH_ROWS)
    record.add_argument("--flush-seconds", type=float, default=DEFAULT_FLUSH_SECONDS)
    record.add_argument("--status-seconds", type=float, default=DEFAULT_STATUS_SECONDS)

    # -- inspection --------------------------------------------------------
    status = sub.add_parser("status", help="show capture and broker coverage")
    status.add_argument("--settings", default="settings.json")
    status.add_argument("--asset", default=None)

    # -- reverse engineering ----------------------------------------------
    listen = sub.add_parser(
        "listen", help="record every browser WebSocket frame for discovery"
    )
    listen.add_argument("--settings", default="settings.json")
    listen.add_argument("--host", default=DEFAULT_CAPTURE_HOST)
    listen.add_argument("--port", type=int, default=DEFAULT_CAPTURE_PORT)

    mark = sub.add_parser("mark", help="label a moment inside a live capture")
    mark.add_argument("label")
    mark.add_argument(
        "--url", default=f"ws://{DEFAULT_CAPTURE_HOST}:{DEFAULT_CAPTURE_PORT}"
    )

    review = sub.add_parser("review", help="find history requests in a capture")
    review.add_argument("--settings", default="settings.json")
    review.add_argument("--session", default=None)
    review.add_argument("--write", action="store_true")

    assets = sub.add_parser(
        "assets", help="build the asset registry from a captured catalogue"
    )
    assets.add_argument("--settings", default="settings.json")
    assets.add_argument("--session", default=None)
    assets.add_argument(
        "--output",
        default=None,
        help="registry path (default: asset_names.json at the repo root)",
    )
    assets.add_argument("--min-items", type=int, default=5)
    assets.add_argument("--write", action="store_true")
    assets.add_argument(
        "--pin",
        action="store_true",
        help="write asset.active_id for the configured symbol",
    )

    handshake = sub.add_parser(
        "handshake", help="connect directly with the local ssid and print the handshake"
    )
    handshake.add_argument("--settings", default="settings.json")
    handshake.add_argument("--url", default=DEFAULT_HANDSHAKE_URL)
    handshake.add_argument("--seconds", type=float, default=DEFAULT_SECONDS)
    handshake.add_argument("--frames", type=int, default=DEFAULT_MAX_FRAMES)

    # -- broker history ----------------------------------------------------
    def add_history_options(target: argparse.ArgumentParser) -> None:
        target.add_argument("--settings", default="settings.json")
        target.add_argument("--asset", default=None)
        target.add_argument("--page-size", type=int, default=DEFAULT_PAGE_SIZE)
        target.add_argument("--max-pages", type=int, default=DEFAULT_MAX_PAGES)
        target.add_argument("--pace-seconds", type=float, default=DEFAULT_PACE_SECONDS)
        target.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS)

    fetch = sub.add_parser("fetch", help="fetch a broker date range")
    add_history_options(fetch)
    fetch.add_argument("--start", default=None)
    fetch.add_argument("--end", default=None)
    fetch.add_argument("--hours", type=float, default=None)
    fetch.add_argument("--days", type=float, default=None)
    fetch.add_argument("--max-days", type=float, default=DEFAULT_MAX_DAYS)
    fetch.add_argument("--weekdays", default=None, help="e.g. mon-fri")
    fetch.add_argument("--time-window", default=None, help="e.g. 07:00-18:00 UTC")
    fetch.add_argument("--chunk-hours", type=float, default=24.0)
    fetch.add_argument("--resume", action="store_true")
    fetch.add_argument("--merge", action="store_true")
    fetch.add_argument("--dry-run", action="store_true")
    fetch.add_argument("--json", action="store_true")
    fetch.add_argument("--quiet", action="store_true")

    retention = sub.add_parser("probe", help="probe how far back the broker serves")
    add_history_options(retention)
    retention.add_argument("--days", default="1,7,30", help="comma-separated lookbacks")
    retention.add_argument("--json", action="store_true")

    merge = sub.add_parser("merge", help="merge stored range files")
    merge.add_argument("--settings", default="settings.json")
    merge.add_argument("--asset", default=None)
    merge.add_argument("--start", required=True)
    merge.add_argument("--end", required=True)

    split = sub.add_parser("split", help="split a range into one CSV per UTC day")
    split.add_argument("--settings", default="settings.json")
    split.add_argument("--asset", default=None)
    split.add_argument("--start", required=True)
    split.add_argument("--end", required=True)
    split.add_argument("--dest", default=None)

    return parser


def _capture_root(settings: Settings) -> Path:
    return settings.storage.data_root / "capture"


# -- live capture ----------------------------------------------------------


def _record(args: argparse.Namespace) -> int:
    settings = load_settings(args.settings, repo_root=ROOT)
    symbol = settings.asset.symbol
    registry = AssetRegistry.load(default_registry_path(settings.repo_root))
    expected_active_id = resolve_expected_active_id(settings, args.active_id, registry)

    if expected_active_id is None and not registry:
        LOGGER.error(
            "asset identity unresolved: asset.active_id is null and the asset "
            "registry is empty; run `history_data assets --write`, or pass --active-id"
        )
        return 2

    config = CaptureConfig(
        settings=settings,
        symbol=symbol,
        history_root=_history_root(settings),
        run_id=new_capture_id(symbol),
        expected_active_id=expected_active_id,
        flush_rows=args.flush_rows,
        flush_seconds=args.flush_seconds,
        status_seconds=args.status_seconds,
    )

    LOGGER.info(
        "[START] capture run=%s symbol=%s active_id=%s registry=%d root=%s receiver=%s:%s",
        config.run_id,
        config.symbol,
        config.expected_active_id or "from-catalogue",
        len(registry),
        config.history_root,
        config.receiver_host,
        config.receiver_port,
    )

    try:
        counters = asyncio.run(run_capture(config, registry=registry))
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
    asset = _asset(settings, args.asset)
    root = _history_root(settings)

    print(f"history root : {root}")
    print("")
    print("live capture:")
    for line in read_status(root).describe():
        print(f"  {line}")
    print("")
    print("broker history:")
    for line in describe_history(root, asset):
        print(f"  {line}")
    return 0


# -- reverse engineering ---------------------------------------------------


def _listen(args: argparse.Namespace) -> int:
    settings = load_settings(args.settings, repo_root=ROOT)
    writer = CaptureWriter(root=_capture_root(settings), session_id=new_session_id())
    LOGGER.info("Capture session: %s", writer.directory)
    LOGGER.info(
        "Reload the IQ Option page with the extension enabled, then use "
        "`history_data mark <label>` before each action."
    )
    try:
        asyncio.run(serve_capture(args.host, args.port, writer))
    except KeyboardInterrupt:
        LOGGER.info("[STOP] capture interrupted")
    except OSError as exc:
        LOGGER.error("cannot listen on %s:%s: %s", args.host, args.port, exc)
        return 2
    finally:
        writer.close()
    LOGGER.info(
        "[STOP] frames=%d markers=%d file=%s",
        writer.frames,
        writer.markers,
        writer.path,
    )
    return 0


def _mark(args: argparse.Namespace) -> int:
    async def send() -> None:
        async with websockets.connect(args.url) as socket:
            await socket.send(
                json.dumps({"source": MARKER_SOURCE, "label": args.label})
            )

    try:
        asyncio.run(send())
    except (OSError, WebSocketException):
        LOGGER.error("no listener at %s; start `history_data listen` first", args.url)
        return 2
    print(f"marked: {args.label}")
    return 0


def _assets(args: argparse.Namespace) -> int:
    settings = load_settings(args.settings, repo_root=ROOT)
    try:
        path = _resolve_session(settings, args.session)
    except FileNotFoundError as exc:
        LOGGER.error("%s", exc)
        return 2

    _, records = load_session(path)
    catalogues = find_catalogues(records, min_items=args.min_items)
    if not catalogues:
        print(f"capture : {path}")
        print("no instrument catalogue found in this capture")
        print("  -> keep `listen` running and reload the IQ Option page")
        return 1

    best = best_catalogue(catalogues)
    assert best is not None
    registry = registry_from(best)

    print(f"capture  : {path}")
    print("candidates:")
    for catalogue in catalogues[:8]:
        print("  " + catalogue.describe())
    print("")
    print(f"selected : {best.frame_name} ({best.count} instruments)")
    for entry in list(registry)[:10]:
        display = f"  {entry.display_name}" if entry.display_name else ""
        print(f"  {entry.active_id:<8} {entry.name}{display}")
    if len(registry) > 10:
        print(f"  ... {len(registry) - 10} more")

    symbol = settings.asset.symbol
    resolved = registry.id_for(symbol)
    print("")
    if resolved is None:
        print(f"symbol   : {symbol!r} not present in this catalogue")
    else:
        print(f"symbol   : {symbol!r} -> active_id {resolved}")
        if settings.asset.active_id is not None:
            print(f"settings : asset.active_id is {settings.asset.active_id}")

    if args.write:
        output = Path(args.output) if args.output else default_registry_path(ROOT)
        write_registry(registry, output)
        print(f"wrote    : {output} ({len(registry)} entries)")

    if args.pin:
        if resolved is None:
            print(f"not pinned: {symbol!r} is not in the catalogue")
            return 1
        pin_active_id(Path(args.settings), registry, symbol)
        print(f"pinned   : asset.active_id={resolved} in {args.settings}")
    return 0


def _resolve_session(settings: Settings, value: Optional[str]) -> Path:
    root = _capture_root(settings)
    if not value:
        return latest_session(root)
    candidate = Path(value)
    if candidate.is_file():
        return candidate
    if candidate.is_dir():
        frames = candidate / "frames.jsonl"
        if frames.is_file():
            return frames
    frames = root / value / "frames.jsonl"
    if frames.is_file():
        return frames
    raise FileNotFoundError(f"no capture session matching {value!r} under {root}")


def _review(args: argparse.Namespace) -> int:
    settings = load_settings(args.settings, repo_root=ROOT)
    try:
        path = _resolve_session(settings, args.session)
    except FileNotFoundError as exc:
        LOGGER.error("%s", exc)
        return 2

    report = analyze(path)
    for line in report.describe():
        print(line)
    if args.write:
        target = path.parent / "review.md"
        target.write_text(render_markdown(report), encoding="utf-8")
        print(f"wrote {target}")
    return 0


def _handshake(args: argparse.Namespace) -> int:
    from iqoption_api.session import load_ssid, mask

    try:
        ssid = load_ssid(repo_root=ROOT)
    except Exception as exc:  # session errors must read clearly, not traceback
        LOGGER.error("%s", exc)
        return 2

    print(f"connecting to {args.url} as {mask(ssid)}")
    try:
        frames = asyncio.run(
            handshake_probe(args.url, ssid, seconds=args.seconds, max_frames=args.frames)
        )
    except (OSError, WebSocketException) as exc:
        LOGGER.error("connection failed: %s", exc)
        return 1

    for line in summarize_handshake(frames):
        print(line)
    return 0


# -- broker history --------------------------------------------------------


def _build_source(settings: Settings) -> HistorySource:
    """Return the live history source.

    The wire request frame is discovered by ``listen``/``review`` and encoded in
    ``iqoption_api``. Until that lands, fetching fails closed instead of
    inventing a frame.
    """

    raise ProtocolUnknown(
        "the broker history request frame has not been discovered yet; "
        "run `history_data listen`, reload the IQ page, then `history_data review`, "
        "and use --dry-run to inspect the request plan in the meantime"
    )


def _range_from_args(args: argparse.Namespace) -> tuple[int, int]:
    return resolve_range(
        start=args.start,
        end=args.end,
        hours=args.hours,
        days=args.days,
        max_days=args.max_days,
    )


def _print_plan(
    asset: str,
    start: int,
    end: int,
    window,
    args: argparse.Namespace,
) -> None:
    chunk_seconds = max(60, int(args.chunk_hours * 3600))
    chunks = plan_chunks(start, end, window=window, chunk_seconds=chunk_seconds)
    print(f"asset        : {asset}")
    print(f"range        : {format_utc(start)} -> {format_utc(end)}")
    print(f"duration     : {format_duration(end - start)}")
    print(f"window       : {window.describe()}")
    print(f"page size    : {args.page_size}")
    print(f"chunk        : {format_duration(chunk_seconds)}")
    print(f"chunks       : {len(chunks)} (of {(end - start) // chunk_seconds + 1} total)")
    for chunk_start, chunk_end in chunks[:10]:
        print(f"  {format_utc(chunk_start)} -> {format_utc(chunk_end)}")
    if len(chunks) > 10:
        print(f"  ... {len(chunks) - 10} more")
    print("")
    print("wire request : not discovered yet (run listen + review)")


def _fetch(args: argparse.Namespace) -> int:
    settings = load_settings(args.settings, repo_root=ROOT)
    asset = _asset(settings, args.asset)
    root = _history_root(settings)

    start, end = _range_from_args(args)
    window = build_window(args.weekdays, args.time_window)

    if args.dry_run:
        _print_plan(asset, start, end, window, args)
        return 0

    if args.resume:
        checkpoint = load_checkpoint(root, asset)
        anchor = checkpoint.get("last_successful_anchor")
        if anchor:
            end = min(end, int(anchor))
            if end <= start:
                print(f"{asset}: already covered to {format_utc(start)}")
                return 0

    try:
        source = _build_source(settings)
    except ProtocolUnknown as exc:
        LOGGER.error("%s", exc)
        return 2

    if not args.quiet:
        print(
            f"{asset}: fetching {format_utc(start)} -> {format_utc(end)} "
            f"({format_duration(end - start)}) window={window.describe()}"
        )

    def progress(result, pages: int) -> None:
        if args.quiet:
            return
        anchor_text = format_utc(result.actual_first) if result.actual_first else "?"
        print(
            f"\r  page {pages} anchor {anchor_text} ticks {len(result.ticks)}",
            end="",
            flush=True,
        )

    result = asyncio.run(
        fetch_range(
            source,
            asset,
            start,
            end,
            page_size=args.page_size,
            max_pages=args.max_pages,
            timeout=args.timeout,
            pace_seconds=args.pace_seconds,
            window=window,
            progress=None if args.quiet else progress,
        )
    )
    if not args.quiet:
        print()

    if not result.ticks:
        print(f"{asset}: no ticks returned ({result.status})")
        save_checkpoint(
            root,
            asset,
            requested_start=start,
            requested_end=end,
            last_error="; ".join(result.errors) if result.errors else None,
        )
        return 1 if result.errors else 0

    path = write_history_csv(
        range_path(root, asset, start, end), result.ticks, asset=asset
    )
    manifest = write_session_manifest(
        session_manifest_path(root, asset, start, end),
        result,
        page_size=args.page_size,
        pace_seconds=args.pace_seconds,
        window=window.describe(),
    )
    save_checkpoint(
        root,
        asset,
        requested_start=start,
        requested_end=end,
        last_successful_anchor=result.actual_first,
        last_error="; ".join(result.errors) if result.errors else None,
    )

    if args.merge:
        merged_path, merged_count = merge_history_files(root, asset, start, end)
        if not args.quiet:
            print(f"  merged: {merged_path} ({merged_count} ticks)")

    if not args.quiet:
        print(
            f"  saved {result.count} ticks, span {format_duration(result.actual_span)}, "
            f"coverage {result.coverage_ratio:.1%}, status {result.status}"
        )
        print(f"  csv      : {path}")
        print(f"  manifest : {manifest}")
        print(f"  checkpoint: {checkpoint_path(root, asset)}")
        for error in result.errors[:5]:
            print(f"  warning: {error}")

    if args.json:
        print(json.dumps(result.to_dict(), indent=2, default=str))
    return 0 if result.status in ("completed", "partial") else 1


def _probe(args: argparse.Namespace) -> int:
    settings = load_settings(args.settings, repo_root=ROOT)
    asset = _asset(settings, args.asset)
    days = sorted({int(item) for item in str(args.days).split(",") if item.strip()})

    try:
        source = _build_source(settings)
    except ProtocolUnknown as exc:
        LOGGER.error("%s", exc)
        return 2

    results = asyncio.run(
        probe_retention(
            source, asset, days, page_size=args.page_size, timeout=args.timeout
        )
    )
    if args.json:
        print(json.dumps([item.to_dict() for item in results], indent=2, default=str))
        return 0

    print(f"{'Asset':<16} {'Days':>4} {'Earliest':<20} {'Ticks':>6}  Status")
    for item in results:
        earliest = format_utc(item.earliest) if item.earliest else "-"
        status = "available" if item.available else (item.error or "no data")
        print(f"{item.asset:<16} {item.days:>4} {earliest:<20} {item.ticks:>6}  {status}")
    return 0


def _merge(args: argparse.Namespace) -> int:
    settings = load_settings(args.settings, repo_root=ROOT)
    asset = _asset(settings, args.asset)
    start, end = resolve_range(start=args.start, end=args.end, max_days=DEFAULT_MAX_DAYS * 12)
    path, count = merge_history_files(_history_root(settings), asset, start, end)
    print(f"Merged {count} ticks into {path}")
    return 0


def _split(args: argparse.Namespace) -> int:
    settings = load_settings(args.settings, repo_root=ROOT)
    asset = _asset(settings, args.asset)
    start, end = resolve_range(start=args.start, end=args.end, max_days=DEFAULT_MAX_DAYS * 12)
    destination = Path(args.dest) if args.dest else None
    rows = split_history_by_day(
        _history_root(settings), asset, start, end, destination=destination
    )
    if not rows:
        print(f"No ticks for {asset} in the requested range")
        return 1
    print(f"{'Day':<12} {'Ticks':>8}  Path")
    for row in rows:
        print(f"{row['day']:<12} {row['ticks']:>8}  {row['path']}")
    return 0


HANDLERS = {
    "record": _record,
    "status": _status,
    "listen": _listen,
    "mark": _mark,
    "review": _review,
    "assets": _assets,
    "handshake": _handshake,
    "fetch": _fetch,
    "probe": _probe,
    "merge": _merge,
    "split": _split,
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
