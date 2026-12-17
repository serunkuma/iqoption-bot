"""Command line for the history tool.

Two commands:

    history_data harvest   reload, scroll, press Ctrl+C, get data
    history_data status    what is stored
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import time
from pathlib import Path
from typing import Iterable, Optional

from settings import SettingsError, load_settings

from engines.storage.ticks import describe_ticks
from iqoption_api import IQOptionError, inspect as frame_inspect

from .capture import (
    COMMAND_SOURCE,
    DEFAULT_CAPTURE_HOST,
    DEFAULT_CAPTURE_PORT,
    CaptureServer,
    CaptureWriter,
    DaemonCaptureServer,
    new_session_id,
)
from .dates import format_utc, resolve_range
from .harvest import (
    DEFAULT_SYMBOL,
    REQUEST_ID_BASE,
    build_candle_request,
    harvest_session,
    latest_state,
    response_summary,
)
from .storage import describe, oldest_stored_id

ROOT = Path(__file__).resolve().parents[2]
LOGGER = logging.getLogger("iqoption_bot.history_data")

STATUS_INTERVAL_SECONDS = 5.0
ADVICE_AFTER_SECONDS = 15.0


def _request_id_base() -> int:
    """Per-process request id range so concurrent harvests cannot collide."""

    return REQUEST_ID_BASE + (os.getpid() % 900) * 1000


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
    harvest.add_argument("account", help="account name declared in settings.json")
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
    harvest.add_argument("--host", default=None, help="bridge host override (default: account bridge)")
    harvest.add_argument("--port", type=int, default=None, help="bridge port override (default: account bridge_port)")
    harvest.add_argument("--no-derive", action="store_true", help="skip derived ticks")
    harvest.add_argument(
        "--no-validate", action="store_true", help="skip the 5s->60s rollup check"
    )
    harvest.add_argument(
        "--pan-once",
        action="store_true",
        help="send one chart pan after the first candles arrive, then stop",
    )
    harvest.add_argument(
        "--pan-method",
        choices=("wheel", "drag"),
        default="wheel",
        help="how the extension should pan the chart",
    )
    harvest.add_argument("--pan-pixels", type=int, default=400)
    harvest.add_argument(
        "--pan-wait",
        type=float,
        default=10.0,
        help="seconds to wait for new candles after a pan",
    )
    harvest.add_argument(
        "--request-once",
        action="store_true",
        help="send one get-candles request after the first candles arrive, then stop",
    )
    harvest.add_argument(
        "--request-count",
        type=int,
        default=200,
        help="bars to ask for per request (grows automatically)",
    )
    harvest.add_argument(
        "--max-count",
        type=int,
        default=2000,
        help="upper bound for the adaptive batch size",
    )
    harvest.add_argument(
        "--request-wait",
        type=float,
        default=10.0,
        help="seconds to wait for the response to our request",
    )
    harvest.add_argument(
        "--backfill",
        action="store_true",
        help="keep requesting older windows until the target or the start of history",
    )
    harvest.add_argument(
        "--anchor-session",
        default=None,
        help="existing capture session whose live candle ids seed --backfill",
    )
    harvest.add_argument(
        "--max-requests",
        type=int,
        default=200,
        help="stop after this many requests in a backfill run",
    )
    harvest.add_argument(
        "--pace-seconds",
        type=float,
        default=0.5,
        help="pause between backfill requests",
    )

    harvest.add_argument(
        "--capture-trade",
        action="store_true",
        help="record one manual demo trade and print the frames it produced",
    )
    harvest.add_argument(
        "--trade-wait",
        type=float,
        default=8.0,
        help="seconds to keep listening after an order is detected",
    )

    status = sub.add_parser("status", help="show stored candles and derived rows")

    synth = sub.add_parser(
        "synthesize-ticks",
        help="fill 5s candles with synthetic ticks calibrated from live ticks",
    )
    synth.add_argument("--asset", default="US2000_N")
    synth.add_argument("--bars", default=None, help="candle CSV; defaults to stored 5s")
    synth.add_argument(
        "--live-ticks", default=None, help="live tick CSV used for density calibration"
    )
    synth.add_argument("--output", default=None)
    synth.add_argument("--size", type=int, default=5)
    synth.add_argument("--tick-size", type=float, default=0.01)
    synth.add_argument("--seed", type=int, default=42)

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


def _advise(writer: CaptureWriter) -> None:
    if writer.candles == 0:
        print(
            "warning  : no candles yet. If the chart was already open, "
            "reload the page (F5)."
        )
    else:
        print(
            f"receiving: {writer.candles} candle responses so far - keep scrolling."
        )


async def _send_request(server: CaptureServer, symbol: str, count: int) -> Optional[dict]:
    """Ask the broker for the window just before the oldest candle we have."""

    state = latest_state(server.writer.path, symbol)
    if state is None:
        print(f"request  : no candles for {symbol!r} yet; nothing to page from")
        return None

    request_id = _request_id_base() + 1
    to_id = int(state["oldest_id"]) - 1
    from_id = max(1, to_id - max(1, count) + 1)
    frame = build_candle_request(
        active_id=state["active_id"],
        size=state["size"],
        from_id=from_id,
        to_id=to_id,
        request_id=request_id,
        local_time=int(time.time() * 1000) % 1_000_000,
    )
    print(
        f"request  : active_id={state['active_id']} size={state['size']}s "
        f"from_id={from_id} -> to_id={to_id} (request_id={request_id})"
    )
    sent = await server.send_one(
        {"source": COMMAND_SOURCE, "action": "send", "frame": frame, "id": 1},
        active_id=int(state["active_id"]),
    )
    if sent == 0:
        print("request  : no extension connected; is the IQ page open?")
        return None
    return {
        "id": request_id,
        "frame": frame,
        "at": asyncio.get_running_loop().time(),
        "summary": None,
    }


async def _listen(
    server: CaptureServer,
    *,
    symbol: str,
    pan_once: bool,
    pan_method: str,
    pan_pixels: int,
    pan_wait: float,
    request_once: bool,
    request_count: int,
    request_wait: float,
    capture_trade: bool = False,
    trade_wait: float = 8.0,
) -> tuple[Optional[dict], Optional[dict]]:
    """Serve the extension, print progress, and optionally run one probe."""

    serve_task = asyncio.create_task(server.serve())
    loop = asyncio.get_running_loop()
    started = loop.time()
    advised = False
    pan: Optional[dict] = None
    request: Optional[dict] = None
    order_at: Optional[float] = None

    try:
        while not serve_task.done():
            await asyncio.sleep(STATUS_INTERVAL_SECONDS)
            if serve_task.done():
                break

            if not advised and loop.time() - started >= ADVICE_AFTER_SECONDS:
                advised = True
                _advise(server.writer)

            if capture_trade:
                if order_at is None and frame_inspect.contains_order(server.writer.path):
                    order_at = loop.time()
                    print("order    : detected; collecting the reply and events")
                elif order_at is not None and loop.time() - order_at >= trade_wait:
                    break
                print(
                    f"  frames={server.writer.frames} "
                    f"candles={server.writer.candles}",
                    flush=True,
                )
                continue

            if request_once and request is None and server.writer.candles > 0:
                request = await _send_request(server, symbol, request_count)
                if request is None:
                    break

            if request is not None and loop.time() - request["at"] >= request_wait:
                request["summary"] = response_summary(
                    server.writer.path, request["id"]
                )
                request["acks"] = server.acks
                break

            if (
                not request_once
                and pan_once
                and pan is None
                and server.writer.candles > 0
            ):
                sent = await server.send_all(
                    {
                        "source": COMMAND_SOURCE,
                        "action": "pan",
                        "method": pan_method,
                        "pixels": pan_pixels,
                        "id": 1,
                    }
                )
                pan = {
                    "sent": sent,
                    "before": server.writer.candles,
                    "at": loop.time(),
                }
                if sent == 0:
                    print("pan      : no extension connected; is the IQ page open?")
                    pan["delta"] = None
                    break
                print(
                    f"pan      : sent ({pan_method}, {pan_pixels}px) to {sent} "
                    f"client(s); waiting {pan_wait:g}s for new candles"
                )

            if pan is not None and loop.time() - pan["at"] >= pan_wait:
                pan["after"] = server.writer.candles
                pan["delta"] = pan["after"] - pan["before"]
                break

            print(
                f"  frames={server.writer.frames} candles={server.writer.candles}",
                flush=True,
            )

        if serve_task.done():
            exception = serve_task.exception()
            if exception is not None:
                raise exception
    finally:
        serve_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await serve_task

    return pan, request


def _report_pan(pan: Optional[dict]) -> None:
    if pan is None:
        return
    if pan.get("sent", 0) == 0:
        print("result   : no extension connected, so nothing was sent")
        return
    delta = pan.get("delta")
    if delta is None:
        print("result   : pan sent but no result captured")
    elif delta > 0:
        print(f"result   : pan works - {delta} new candle responses after the pan")
    else:
        print(
            "result   : no new candles after the pan. The chart may ignore "
            "synthetic input; try --pan-method drag."
        )


def _report_request(request: Optional[dict]) -> None:
    if request is None:
        return
    if request.get("acks", 0) == 0:
        print(
            "result   : the extension did not acknowledge the command. "
            "Reload the extension in chrome://extensions, then reload the page."
        )
        return
    summary = request.get("summary")
    if summary is None:
        print(
            "result   : the extension sent the frame, but no response came back "
            "for our request_id. The broker may ignore foreign request ids."
        )
        return
    if summary["count"] == 0:
        print("result   : the broker returned no candles for that range")
        return
    first = summary.get("first")
    last = summary.get("last")
    span = ""
    if first is not None and last is not None:
        span = f"  {format_utc(first)} -> {format_utc(last)}"
    print(f"result   : works - {summary['count']} candles{span}")


async def _await_response(path: Path, request_id: int, timeout: float) -> Optional[dict]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        # Match only the tail of the live capture: the response we just asked
        # for lands at the end of the file, and the stream grows quickly.
        summary = response_summary(path, request_id, tail_bytes=2_000_000)
        if summary is not None:
            return summary
        if loop.time() >= deadline:
            return None
        await asyncio.sleep(0.2)


async def _backfill_loop(
    server: CaptureServer,
    symbol: str,
    root: Path,
    *,
    count: int,
    max_count: int,
    wait: float,
    max_requests: int,
    pace: float,
    target_start: Optional[int],
    anchor_path: Optional[Path] = None,
) -> dict:
    """Ask for older and older windows until the target or the start of history."""

    result = {"requests": 0, "candles": 0, "earliest": None, "stop": "", "batch": 0}
    loop = asyncio.get_running_loop()

    # Wait for page-load candles or a live chart frame so we know the id space.
    # A caller can seed the anchor from an earlier capture when the chart tabs
    # are not streaming right now (the target window may still be below it).
    state = latest_state(anchor_path, symbol) if anchor_path is not None else None
    if state is None:
        deadline = loop.time() + max(30.0, wait * 3)
        while loop.time() < deadline:
            state = latest_state(server.writer.path, symbol)
            if state is not None:
                break
            await asyncio.sleep(1.0)

    if state is None:
        result["stop"] = "no candles for this symbol yet"
        return result

    waiter = getattr(server, "wait_ready", None)
    if callable(waiter):
        await waiter()
    stored = (
        None
        if anchor_path is not None
        else oldest_stored_id(root, state["asset"], state["size"])
    )
    anchor = min(state["oldest_id"], stored) if stored is not None else state["oldest_id"]
    result["earliest"] = state["oldest_start"]
    batch = max(1, count)
    result["batch"] = batch
    print(
        f"backfill : {state['asset']} {state['size']}s, paging below candle_id {anchor}, "
        f"batch {batch}"
    )

    no_progress = 0
    base_id = _request_id_base()
    for index in range(max(1, max_requests)):
        request_id = base_id + 1 + index
        to_id = anchor - 1
        from_id = max(1, to_id - batch + 1)
        if to_id < from_id:
            result["stop"] = "reached the start of the id range"
            break
        requested = to_id - from_id + 1

        frame = build_candle_request(
            active_id=state["active_id"],
            size=state["size"],
            from_id=from_id,
            to_id=to_id,
            request_id=request_id,
            local_time=int(time.time() * 1000) % 1_000_000,
        )
        sent = await server.send_one(
            {"source": COMMAND_SOURCE, "action": "send", "frame": frame, "id": index + 1},
            active_id=int(state["active_id"]),
        )
        if sent == 0:
            result["stop"] = "extension disconnected"
            break
        result["requests"] += 1

        summary = await _await_response(server.writer.path, request_id, wait)
        if summary is None:
            no_progress += 1
            result["stop"] = "no response"
            if no_progress >= 2:
                break
            continue

        if summary["count"] == 0:
            result["stop"] = "broker returned no more candles"
            break

        no_progress = 0
        result["candles"] += summary["count"]
        if summary.get("first") is not None:
            earliest = result["earliest"]
            result["earliest"] = (
                summary["first"] if earliest is None else min(earliest, summary["first"])
            )

        new_anchor = summary.get("min_id")
        if new_anchor is None or new_anchor >= anchor:
            no_progress += 1
            if no_progress >= 2:
                result["stop"] = "candle ids stopped moving"
                break
        else:
            anchor = new_anchor

        # Grow the window while the broker keeps answering in full.
        if summary["count"] >= requested and batch < max_count:
            batch = min(max_count, batch * 2)
            result["batch"] = batch
            print(f"  batch size -> {batch}", flush=True)

        if (
            target_start is not None
            and result["earliest"] is not None
            and result["earliest"] <= target_start
        ):
            result["stop"] = "target reached"
            break

        print(
            f"  request {index + 1}: +{summary['count']} candles, "
            f"earliest {format_utc(result['earliest']) if result['earliest'] else '?'}",
            flush=True,
        )
        if index < max_requests - 1:
            await asyncio.sleep(max(0.0, pace))
    else:
        result["stop"] = "request limit reached"

    return result


def _report_backfill(result: Optional[dict]) -> None:
    if result is None:
        return
    print(
        f"backfill : {result['requests']} requests, {result['candles']} candles, "
        f"batch={result.get('batch', 0)}, stop={result['stop'] or 'done'}"
    )
    if result.get("earliest") is not None:
        print(f"earliest : {format_utc(result['earliest'])}")


async def _run_backfill(
    server: CaptureServer,
    symbol: str,
    root: Path,
    *,
    count: int,
    max_count: int,
    wait: float,
    max_requests: int,
    pace: float,
    target_start: Optional[int],
    anchor_path: Optional[Path] = None,
) -> dict:
    serve_task = asyncio.create_task(server.serve())
    try:
        return await _backfill_loop(
            server,
            symbol,
            root,
            count=count,
            max_count=max_count,
            wait=wait,
            max_requests=max_requests,
            pace=pace,
            target_start=target_start,
            anchor_path=anchor_path,
        )
    finally:
        serve_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await serve_task


def _record_session(settings, args, symbol: str, window) -> Optional[Path]:
    writer = CaptureWriter(root=_capture_root(settings), session_id=new_session_id())
    server = DaemonCaptureServer(
        settings,
        args.host,
        args.port,
        writer,
        run_id=f"history-{writer.session_id}",
    )

    print(f"capture  : {writer.directory}")
    if args.capture_trade:
        print("1. Reload the IQ Option page now (F5).")
        print("2. Open Bitcoin Cash OTC and place ONE demo trade at minimum stake.")
        print("3. The tool stops by itself a few seconds after it sees the order.")
        print("")
        try:
            asyncio.run(
                _listen(
                    server,
                    symbol=symbol,
                    pan_once=False,
                    pan_method="wheel",
                    pan_pixels=0,
                    pan_wait=0.0,
                    request_once=False,
                    request_count=0,
                    request_wait=0.0,
                    capture_trade=True,
                    trade_wait=args.trade_wait,
                )
            )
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

    if args.backfill:
        print("1. Reload the IQ Option page now (F5) so the chart requests its history.")
        print("2. The tool will page backwards until the target or the start of history.")
        print("")
        result: Optional[dict] = None
        try:
            result = asyncio.run(
                _run_backfill(
                    server,
                    symbol,
                    settings.storage.history_root,
                    count=args.request_count,
                    max_count=args.max_count,
                    wait=args.request_wait,
                    max_requests=args.max_requests,
                    pace=args.pace_seconds,
                    target_start=window[0] if window else None,
                    anchor_path=getattr(args, "_anchor_path", None),
                )
            )
        except KeyboardInterrupt:
            print("")
            print(f"stopped  : frames={writer.frames} candles={writer.candles}")
        except (OSError, RuntimeError, SettingsError, IQOptionError) as exc:
            LOGGER.error(
                "cannot start history capture on %s:%s (%s)",
                args.host,
                args.port,
                exc,
            )
            writer.close()
            return None
        finally:
            writer.close()
        _report_backfill(result)
        return writer.path

    print("1. Reload the IQ Option page now (F5) so the chart requests its history.")
    if args.request_once:
        print("2. The tool will send one get-candles request once candles arrive.")
    elif args.pan_once:
        print("2. The tool will send one pan once candles arrive, then stop.")
    else:
        print("2. Then scroll left to reach further back.")
        print("Press Ctrl+C when you have gone far enough.")
    print("")

    pan: Optional[dict] = None
    request: Optional[dict] = None
    try:
        pan, request = asyncio.run(
            _listen(
                server,
                symbol=symbol,
                pan_once=args.pan_once,
                pan_method=args.pan_method,
                pan_pixels=args.pan_pixels,
                pan_wait=args.pan_wait,
                request_once=args.request_once,
                request_count=args.request_count,
                request_wait=args.request_wait,
            )
        )
    except KeyboardInterrupt:
        print("")
        print(f"stopped  : frames={writer.frames} candles={writer.candles}")
    except (OSError, RuntimeError, SettingsError, IQOptionError) as exc:
        LOGGER.error(
            "cannot start history capture on %s:%s (%s)",
            args.host,
            args.port,
            exc,
        )
        writer.close()
        return None
    finally:
        writer.close()

    _report_pan(pan)
    _report_request(request)
    return writer.path


def _harvest(args: argparse.Namespace) -> int:
    settings = load_settings(
        "settings.json", account=args.account, repo_root=ROOT
    )
    if args.host is None:
        args.host = settings.bridge.host
    if args.port is None:
        args.port = settings.bridge.port
    root = settings.storage.history_root
    symbol = args.symbol or settings.asset.symbol or DEFAULT_SYMBOL

    if args.capture_trade:
        if args.session:
            path = _resolve_session(settings, args.session)
        else:
            path = _record_session(settings, args, symbol, None)
        if path is None:
            return 2
        for line in frame_inspect.render(path):
            print(line)
        return 0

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
        if getattr(args, "anchor_session", None):
            try:
                args._anchor_path = _resolve_session(settings, args.anchor_session)
            except FileNotFoundError as exc:
                LOGGER.error("%s", exc)
                return 2
        path = _record_session(settings, args, symbol, window)
        if path is None:
            return 2

    report = harvest_session(
        path,
        root,
        symbol=symbol,
        derive=not args.no_derive,
        validate=not args.no_validate,
        window=window,
        fallback_name=args.symbol,
    )
    for line in report.describe():
        print(line)
    return 0 if report.candles else 1


def _synthesize(args: argparse.Namespace) -> int:
    from engines.data.tick_synth import (
        default_synthetic_path,
        write_synthetic_ticks,
    )
    from engines.storage.history_csv import candles_path, safe_asset_name

    settings = load_settings("settings.json", repo_root=ROOT)
    from engines.market.assets import AssetRegistry, default_registry_path

    registry = AssetRegistry.load(default_registry_path(ROOT))
    entry = registry.find(args.asset)
    broker_name = entry.name if entry is not None else args.asset
    bars = (
        Path(args.bars)
        if args.bars
        else candles_path(
            settings.storage.history_root, broker_name, args.size
        )
    )
    live = Path(args.live_ticks) if args.live_ticks else (
        settings.storage.tick_root / safe_asset_name(args.asset) / "2026-12-14.csv"
    )
    output = (
        Path(args.output)
        if args.output
        else default_synthetic_path(
            settings.storage.history_root, broker_name, args.size
        )
    )
    report = write_synthetic_ticks(
        bars,
        live,
        output,
        size=args.size,
        tick_size=args.tick_size,
        seed=args.seed,
    )
    profile = report["profile"]
    print(f"wrote    : {report['output']}")
    print(
        f"bars     : {report['bars']}  ticks={report['ticks']}  "
        f"mean/bar={report['mean_ticks_per_bar']:.2f}  "
        f"min={report['min_ticks']} max={report['max_ticks']}"
    )
    print(
        f"profile  : base_ticks={profile.base_ticks:.2f} "
        f"median_range={profile.median_range:.3f} "
        f"median_volume={profile.median_volume:.1f}"
    )
    return 0


def _status(args: argparse.Namespace) -> int:
    settings = load_settings("settings.json", repo_root=ROOT)
    for line in describe(settings.storage.history_root):
        print(line)
    for line in describe_ticks(settings.storage.tick_root):
        print(line)
    return 0


HANDLERS = {
    "harvest": _harvest,
    "status": _status,
    "synthesize-ticks": _synthesize,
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
