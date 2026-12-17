"""Command line for placing Blitz orders on the demo account."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Iterable, Optional

from engines.market.assets import AssetRegistry, default_registry_path
from engines.runtime.daemon_service import ensure_daemon
from engines.runtime.session import broker_journal_path
from iqoption_api import IQClient, IQOptionError, OrderLimits
from iqoption_api import inspect as frame_inspect
from settings import SettingsError, load_settings

ROOT = Path(__file__).resolve().parents[2]
LOGGER = logging.getLogger("iqoption_bot.trade")

DEFAULT_STAKE = 1.0
DEFAULT_SIZE = 30
#: ``None`` means "ask the broker", which is now the safe default.
DEFAULT_PAYOUT: Optional[int] = None


def _payout(value: str) -> Optional[int]:
    """``--payout 85`` sends 85; ``--payout none`` omits the field."""

    text = value.strip().lower()
    if text in ("none", "auto", "omit", ""):
        return None
    try:
        return int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"payout must be a whole percent or 'none', not {value!r}"
        )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools trade",
        description="Place and inspect Blitz orders on a named IQ Option account.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_account(p: argparse.ArgumentParser) -> None:
        p.add_argument("account", help="account name declared in settings.json")
        p.add_argument("--host", default=None)
        p.add_argument(
            "--port",
            type=int,
            default=None,
            help="bridge port override; defaults to the account's bridge_port",
        )

    balance = sub.add_parser("balance", help="show account balances")
    add_account(balance)

    positions = sub.add_parser("positions", help="show open positions")
    add_account(positions)

    quote = sub.add_parser("quote", help="show the live payout quote for an asset")
    add_account(quote)
    quote.add_argument("--asset", required=True, help="symbol, e.g. US2000_N")

    buy = sub.add_parser("buy", help="place one Blitz order")
    add_account(buy)
    buy.add_argument("--asset", required=True, help="symbol, e.g. US2000_N")
    buy.add_argument("--direction", choices=("call", "put"), required=True)
    buy.add_argument("--stake", type=float, default=DEFAULT_STAKE)
    buy.add_argument("--size", type=int, default=DEFAULT_SIZE, help="expiry seconds")
    buy.add_argument(
        "--payout",
        type=_payout,
        default=DEFAULT_PAYOUT,
        help="payout percent; the default asks the broker for the live quote",
    )
    buy.add_argument(
        "--min-payout",
        type=int,
        default=None,
        help="refuse a quote below this percent; defaults to execution.min_payout",
    )
    buy.add_argument(
        "--dry-run", action="store_true", help="print the frame and send nothing"
    )
    buy.add_argument(
        "--max-stake",
        type=float,
        default=None,
        help="hard cap enforced by the client (defaults to the account risk cap)",
    )
    buy.add_argument(
        "--log-frames",
        action="store_true",
        help="write every received frame to data/trade/frames-<ts>.jsonl",
    )
    buy.add_argument(
        "--watch",
        action="store_true",
        help="after the order is confirmed, wait for it to settle",
    )
    buy.add_argument(
        "--expired-in",
        type=int,
        default=None,
        help="probe: override the expired offset in seconds (default: size - 1)",
    )

    watch = sub.add_parser("watch", help="wait for one order to settle")
    add_account(watch)
    watch.add_argument("--option-id", type=int, required=True)
    watch.add_argument("--timeout", type=float, default=180.0)

    inspect = sub.add_parser(
        "inspect", help="explain a frame log: orders, replies, settlements"
    )
    add_account(inspect)
    inspect.add_argument(
        "--file", help="frame log to read; defaults to the newest one under data/"
    )
    inspect.add_argument(
        "--names", action="store_true", help="list frame names instead of orders"
    )
    inspect.add_argument(
        "--grep", help="print frames whose payload contains this text"
    )
    inspect.add_argument(
        "--payout",
        action="store_true",
        help="print frames that mention a payout or quote field",
    )
    inspect.add_argument("--limit", type=int, default=20, help="max frames to print")

    return parser


def _load_for(args) -> Any:
    return load_settings(
        "settings.json", account=args.account, repo_root=ROOT
    )


def _journal_path(settings) -> Path:
    return broker_journal_path(settings)


def _resolve_active_id(symbol: str) -> tuple[int, str]:
    registry = AssetRegistry.load(default_registry_path(ROOT))
    if not registry:
        raise ValueError(
            "asset_names.json is empty; run `history_data harvest` once to build it"
        )
    entry = registry.find(symbol)
    if entry is None:
        raise ValueError(
            f"{symbol!r} is not in the asset registry; try `history_data status --find`"
        )
    return int(entry.active_id), entry.name


async def _run(args, action):
    settings = _load_for(args)
    args._settings = settings
    demo = settings.account_kind != "live"
    max_stake = getattr(args, "max_stake", None)
    if max_stake is None:
        from engines.risk.stake import max_stake_limit

        max_stake = max_stake_limit(settings)
    limits = OrderLimits(
        max_stake=float(max_stake),
        demo_only=demo,
        kill_switch_path=settings.execution.kill_switch_path,
    )
    frame_log = None
    if getattr(args, "log_frames", False):
        stamp = time.strftime("%Y%m%dT%H%M%S")
        frame_log = settings.storage.data_root / "trade" / f"frames-{stamp}.jsonl"
        print(f"frames   : {frame_log}")
    host = args.host or settings.bridge.host
    port = args.port or settings.bridge.port
    daemon_settings = settings
    if host != settings.bridge.host or int(port) != int(settings.bridge.port):
        from dataclasses import replace

        daemon_settings = replace(
            settings,
            bridge=replace(settings.bridge, host=host, port=int(port)),
        )
    client = IQClient(
        host=host,
        port=port,
        journal_path=_journal_path(settings),
        limits=limits,
        frame_log=frame_log,
        daemon=True,
        run_id=f"tool-trade-{os.getpid()}",
        all_frames=True,
        account=settings.account_name,
    )
    try:
        ensure_daemon(daemon_settings, settings_path=settings.source_path)
    except (SettingsError, RuntimeError, OSError) as exc:
        raise SettingsError(str(exc)) from exc
    try:
        await client.connect()
        await client.sync_time()
        return await action(client)
    finally:
        await client.close()


def _balance(args) -> int:
    async def action(client: IQClient):
        return await client.balances()

    balances = asyncio.run(_run(args, action))
    if not balances:
        print("no balances seen")
        return 1
    for balance in balances:
        print(balance.describe())
    return 0


def _quote(args) -> int:
    active_id, name = _resolve_active_id(args.asset)
    settings = _load_for(args)

    async def action(client: IQClient):
        return await client.payout(active_id)

    payout = asyncio.run(_run(args, action))
    floor = int(settings.execution.min_payout)
    if payout is None:
        print(f"payout   : none quoted for {name} ({active_id})")
        return 1
    state = "passes" if int(payout) >= floor else "BELOW FLOOR"
    print(
        f"payout   : {int(payout)}% for {name} ({active_id}); "
        f"floor {floor}% -> {state}"
    )
    return 0


def _positions(args) -> int:
    settings = _load_for(args)
    balance_id = (
        settings.execution.demo_balance_id
        if settings.account_kind != "live"
        else settings.execution.live_balance_id
    )

    async def action(client: IQClient):
        return await client.positions(balance_id=balance_id, timeout=3.0)

    positions = asyncio.run(_run(args, action))
    if not positions:
        print("no open positions")
        return 0
    for position in positions:
        print(position.describe())
    return 0


def _buy(args) -> int:
    active_id, name = _resolve_active_id(args.asset)
    settings = _load_for(args)
    client_min_payout = int(settings.execution.min_payout)
    demo = settings.account_kind != "live"
    balance_id = (
        settings.execution.demo_balance_id
        if demo
        else settings.execution.live_balance_id
    )

    async def action(client: IQClient):
        order = await client.buy(
            active_id=active_id,
            direction=args.direction,
            stake=args.stake,
            expiration_size=args.size,
            payout=args.payout,
            demo=demo,
            balance_id=balance_id,
            dry_run=args.dry_run,
            expired_in=args.expired_in,
            min_payout=(
                args.min_payout
                if args.min_payout is not None
                else client_min_payout
            ),
        )
        if args.dry_run or not args.watch:
            return order, None
        settlement = await client.wait_settlement(
            order.option_id, timeout=args.size + 180.0
        )
        return order, settlement

    order, settlement = asyncio.run(_run(args, action))
    if args.dry_run:
        print(f"dry run - nothing sent. asset={name} active_id={active_id}")
        print(json.dumps(order, indent=2))
        return 0

    print(order.describe())
    print(f"journal : {_journal_path(settings)}")
    if args.watch:
        if settlement is None:
            print("settlement: not seen before the timeout; run `trade positions`")
            return 1
        print(settlement.describe())
    return 0


def _watch(args) -> int:
    async def action(client: IQClient):
        return await client.wait_settlement(args.option_id, timeout=args.timeout)

    settlement = asyncio.run(_run(args, action))
    if settlement is None:
        print("no settlement seen before the timeout")
        return 1
    print(settlement.describe())
    return 0


def _inspect(args) -> int:
    settings = _load_for(args)
    path = Path(args.file) if args.file else frame_inspect.latest_log(settings.storage.data_root)
    if path is None or not path.is_file():
        print("no frame log found; run `trade buy --log-frames` first")
        return 1

    report = frame_inspect.build_report(path)
    if args.names:
        lines = frame_inspect.name_lines(report, limit=args.limit)
    elif args.grep or args.payout:
        needle = args.grep or ""
        frames = (
            frame_inspect.grep(report.frames, needle, limit=args.limit)
            if needle
            else frame_inspect.payout_candidates(report.frames)[: args.limit]
        )
        label = f"grep {needle!r}" if needle else "payout candidates"
        lines = [f"log     : {path}", f"{label:<8}: {len(frames)}", ""]
        for frame in frames:
            lines.append(frame.render())
            lines.append("")
    else:
        lines = report.lines()

    for line in lines:
        print(line)
    return 0


HANDLERS = {
    "balance": _balance,
    "positions": _positions,
    "quote": _quote,
    "buy": _buy,
    "watch": _watch,
    "inspect": _inspect,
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
    except (SettingsError, IQOptionError, ValueError) as exc:
        LOGGER.error("%s", exc)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
