"""IQ Option runner.

Commands:
  paper          Subscribe to ticks, run the selected signal engine, and execute
                 the configured lane: paper (local) or demo (Blitz broker).
  check          Validate settings, calibration, executor, and the selected engine.
  asset-discover Listen for active_ids and print observed identities.
  replay         Feed a JSONL tick fixture through the paper runtime.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import time
import warnings
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from engines.execution.payout_log import PayoutLogger
from engines.execution.blitz import BlitzExecutionEngine
from engines.execution.live_ledger import LiveDayLedger
from engines.execution.paper import PaperExecutionEngine
from engines.data.bars import BarAggregator, bar_size_from_grid, bar_ticks
from engines.market.assets import AssetRegistry, default_registry_path
from engines.market.feed import BridgeFeed
from engines.market.ticks import TickRejected, normalize_tick
from engines.runtime.session import (
    RunSession,
    broker_journal_path,
    execution_fields,
    iso_now,
    ledger_dir,
    new_run_id,
    run_metadata,
)
from engines.signal.lane import build_lane
from engines.signal.calibration import tick_size
from engines.signal.runtime import SignalRuntime
from engines.storage.history_csv import candles_path as history_candles_path
from engines.storage.history_csv import read_candles
from engines.storage.journals import RunJournals
from engines.storage.ticks import TickStore
from engines.telemetry.status import StatusReporter
from iqoption_api import IQClient, IQOptionError, OrderLimits
from iqoption_api.ticks import IDENTITY_FIELDS
from settings import Settings, SettingsError, load_settings
from engines.contracts import Signal

ROOT = Path(__file__).resolve().parent
LOGGER = logging.getLogger("iqoption_bot")


def _signal_row(signal: Signal) -> dict[str, Any]:
    return {
        "timestamp": float(signal.timestamp),
        "asset": signal.asset,
        "direction": signal.direction,
        "entry_price": float(signal.entry_price),
        "duration_seconds": int(signal.duration_seconds),
        "confidence": float(signal.confidence),
        "probability": float(signal.probability),
        "risk_score": float(signal.risk_score),
        "risk_adjusted_edge": float(signal.risk_adjusted_edge),
        "setup_type": signal.setup_type,
        "trigger_context": signal.trigger_context,
        "trade_type": signal.trade_type,
        "signal_valid_for_seconds": int(signal.signal_valid_for_seconds),
        "signal_expires_at": float(signal.signal_expires_at),
        "confidence_is_calibrated_probability": bool(
            signal.confidence_is_calibrated_probability
        ),
        "context": signal.context_snapshot,
    }


def _readiness_fields(runtime: SignalRuntime) -> dict[str, Any]:
    readiness = runtime.readiness or {}
    return {
        "snapshot_ready": readiness.get("snapshot_ready"),
        "market_ready": readiness.get("market_ready"),
        "tick_profiles_ready": readiness.get("tick_profiles_ready"),
        "hour_control_ready": readiness.get("hour_control_ready"),
        "hour_edges_ready": readiness.get("hour_edges_ready"),
        "warmup_reason": readiness.get("warmup_reason"),
    }


def _apply_execution_metadata(
    run_payload: dict[str, Any], execution: Any
) -> None:
    block = run_payload.setdefault("execution", {})
    block.update(execution_fields(execution))
    min_payout = getattr(execution, "min_payout", None)
    if min_payout is not None:
        block["min_payout"] = int(min_payout)


def _heartbeat_payload(
    settings: Settings,
    runtime: SignalRuntime,
    execution: Any,
    feed: BridgeFeed,
    counters: Mapping[str, int],
    *,
    run_id: str,
    status: str,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "run_id": run_id,
        "status": status,
        "mode": settings.mode,
        "asset": settings.asset.symbol,
        "active_id": settings.asset.active_id,
        "ticks": counters.get("ticks", 0),
        "signals": counters.get("signals", 0),
        "trades": counters.get("trades", 0),
        "settlements": counters.get("settlements", 0),
        "stale_ticks": runtime.stale_tick_count,
        "active_trade": bool(getattr(execution, "active_trade", None)),
        "payout": getattr(runtime.state, "payout_rate", None),
        "feed": feed.stats,
        "updated_at": iso_now(),
    }
    payload.update(execution_fields(execution))
    payload.update(_readiness_fields(runtime))
    return payload


async def _heartbeat_loop(
    settings: Settings,
    runtime: SignalRuntime,
    execution: Any,
    feed: BridgeFeed,
    counters: dict[str, int],
    status: StatusReporter,
    *,
    run_id: str,
) -> None:
    while True:
        await asyncio.sleep(settings.telemetry.heartbeat_seconds)
        status.heartbeat(
            _heartbeat_payload(
                settings,
                runtime,
                execution,
                feed,
                counters,
                run_id=run_id,
                status="running",
            )
        )


async def _consume(
    settings: Settings,
    runtime: SignalRuntime,
    execution: Any,
    feed: BridgeFeed,
    journals: RunJournals,
    status: StatusReporter,
    counters: dict[str, int],
    tick_store: Optional[TickStore] = None,
    bar_size: Optional[int] = None,
) -> None:
    consecutive_errors = 0
    aggregator = BarAggregator(bar_size) if bar_size else None
    grid_sequence = 0

    async def handle(tick) -> None:
        nonlocal consecutive_errors
        tick_time = tick.timestamp_ms / 1000.0
        settlement = await execution.on_tick(tick_time, tick.current_price)
        if settlement is not None and settlement.trade is not None:
            counters["settlements"] += 1
            # The demo engine journals its own settlement with the broker ids;
            # paper settlement is journalled here.
            if settlement.trade.mode != "demo":
                status.event(
                    "settlement",
                    trade=settlement.trade.trade_id,
                    outcome=settlement.trade.outcome,
                    status=settlement.trade.status,
                    profit=settlement.trade.profit,
                    source=settlement.trade.settlement_source,
                    late=settlement.trade.late_seconds,
                )
        try:
            signal = runtime.on_tick(tick)
            consecutive_errors = 0
        except Exception:
            consecutive_errors += 1
            LOGGER.exception("Runtime tick failed")
            status.event("runtime_error", count=consecutive_errors)
            if consecutive_errors >= 3:
                raise RuntimeError("halting the lane after repeated runtime errors")
            return
        if signal is None:
            return
        counters["signals"] += 1
        journals.signals.write(_signal_row(signal))
        status.event(
            "signal",
            direction=signal.direction,
            setup=signal.setup_type,
            confidence=signal.confidence,
            entry=signal.entry_price,
        )
        try:
            trade = await execution.on_signal(signal, tick_time, tick.current_price)
        except Exception as exc:
            LOGGER.exception("Execution failed")
            runtime.state.trading_halted = True
            runtime.state.halt_reason = "order_error"
            guard = getattr(execution, "guard", None)
            if guard is not None:
                try:
                    guard.halt("order_error")
                except Exception:
                    pass
            status.event("order_error", detail=str(exc))
            return
        if trade is None:
            return
        counters["trades"] += 1
        status.event(
            "trade_open",
            trade=trade.trade_id,
            mode=trade.mode,
            direction=trade.direction,
            entry=trade.entry_price,
            expiry=trade.expiry_time,
            stake=trade.stake,
            payout=trade.payout,
            option_id=trade.broker_option_id,
        )

    while True:
        raw = await feed.next_tick()
        if raw is None:
            continue
        counters["ticks"] += 1
        if tick_store is not None:
            tick_store.record(raw)
        if journals.ticks is not None:
            journals.ticks.write(
                {
                    "timestamp_ms": raw.timestamp_ms,
                    "asset": raw.asset,
                    "price": raw.current_price,
                    "sequence": raw.sequence,
                }
            )
        if aggregator is None:
            await handle(raw)
            continue
        bar = aggregator.push(raw.timestamp_ms / 1000.0, raw.current_price)
        if bar is None:
            continue
        counters["bars"] += 1
        for pseudo in bar_ticks(
            bar,
            size=bar_size,
            asset=raw.asset,
            sequence_start=grid_sequence + 1,
        ):
            grid_sequence = pseudo.sequence
            counters["grid_ticks"] += 1
            await handle(pseudo)


def _resolve_active_id(settings: Settings, registry: AssetRegistry) -> int:
    if settings.asset.active_id is not None:
        return int(settings.asset.active_id)
    entry = registry.find(settings.asset.symbol)
    if entry is None:
        raise SettingsError(
            f"{settings.asset.symbol!r} is not in the asset registry; run "
            "`runner.py asset-discover` or `history_data harvest` first"
        )
    return int(entry.active_id)


def _build_client(settings: Settings, registry: AssetRegistry) -> IQClient:
    if settings.mode == "paper":
        return IQClient(
            host=settings.bridge.host,
            port=settings.bridge.port,
            assets=registry,
        )
    return IQClient(
        host=settings.bridge.host,
        port=settings.bridge.port,
        journal_path=broker_journal_path(settings),
        limits=OrderLimits(
            max_stake=settings.execution.stake,
            max_open_positions=1,
            max_trades_per_session=None,
            kill_switch_path=settings.execution.kill_switch_path,
            demo_only=settings.execution.demo_only,
        ),
        assets=registry,
    )


def _build_execution(
    settings: Settings,
    client: IQClient,
    runtime: SignalRuntime,
    *,
    calibration,
    run_id: str,
    journals: RunJournals,
    status: StatusReporter,
    registry: AssetRegistry,
):
    if settings.mode == "paper":
        return PaperExecutionEngine(
            settings,
            runtime.state,
            run_id=run_id,
            trade_journal=journals.trades,
        )
    floor = int(settings.execution.min_payout)
    calibration_floor = getattr(calibration, "payout_floor", None)
    if calibration_floor is not None:
        floor = max(floor, int(round(float(calibration_floor) * 100)))
    return BlitzExecutionEngine(
        settings,
        client,
        runtime.state,
        active_id=_resolve_active_id(settings, registry),
        run_id=run_id,
        trade_journal=journals.trades,
        event_sink=lambda kind, fields: status.event(kind, **fields),
        min_payout=floor,
        payout_logger=PayoutLogger(
            settings.storage.payout_root,
            source=settings.mode,
        ),
        demo=settings.mode != "live",
        balance_id=settings.execution.live_balance_id,
        live_ledger=(
            LiveDayLedger(
                settings.execution.live_ledger_root,
                stake=settings.execution.stake,
            )
            if settings.mode == "live"
            else None
        ),
    )


async def _run_paper_async(
    settings: Settings,
    *,
    include_ticks: bool,
) -> int:
    settings.validate_for_mode()
    if settings.mode == "live":
        kill_switch = Path(settings.execution.kill_switch_path)
        if kill_switch.exists():
            raise SettingsError(
                f"kill switch present at {kill_switch}; refusing to start the "
                "live lane"
            )
    lane = build_lane(settings)
    calibration = lane.calibration
    package = lane.package
    observation_grid = (
        getattr(package, "observation_grid", "tick") if package is not None else "tick"
    )
    bar_size = bar_size_from_grid(observation_grid) if package is not None else None
    session = RunSession.open(
        settings,
        lane=lane,
        calibration=calibration,
        prefix=settings.mode,
        include_ticks=include_ticks,
    )
    run_id = session.run_id
    journals = session.journals
    status = session.status
    runtime = SignalRuntime(
        settings,
        calibration,
        lane.trigger,
        candidate_ledger=session.ledger,
        run_id=run_id,
    )
    registry = AssetRegistry.load(default_registry_path(settings.repo_root))
    entry = registry.find(settings.asset.symbol)
    history_asset = entry.name if entry is not None else settings.asset.symbol
    seeded_candles = read_candles(
        history_candles_path(settings.storage.history_root, history_asset, 60),
        size=60,
        limit=75,
    )
    if seeded_candles:
        runtime.seed_candles(seeded_candles, now=time.time())
        LOGGER.info(
            "seeded %d broker candles from history; tick profiles remain live",
            len(seeded_candles),
        )
    client = _build_client(settings, registry)
    tick_store = TickStore(settings.storage.tick_root, settings.asset.symbol)
    feed: Optional[BridgeFeed] = None
    execution = None
    counters: Counter[str] = session.counters
    run_payload = session.payload
    run_payload["seed"] = {
        "candles": len(seeded_candles),
        "source": "broker_seed",
        "asset": history_asset,
    }
    run_payload["signal"]["observation_grid"] = observation_grid
    if bar_size:
        LOGGER.info(
            "observation grid %s: raw ticks are aggregated into %ds bars before "
            "the signal engine sees them",
            observation_grid,
            bar_size,
        )
    heartbeat_task: Optional[asyncio.Task] = None
    worker_task: Optional[asyncio.Task] = None
    last_tick_time: Optional[float] = None
    failed = False

    if settings.mode == "demo":
        LOGGER.warning(
            "[MODE] demo - broker demo orders WILL be sent via ws://%s:%d; "
            "kill switch %s",
            settings.bridge.host,
            settings.bridge.port,
            settings.execution.kill_switch_path,
        )
    elif settings.mode == "live":
        LOGGER.warning(
            "[MODE] LIVE - REAL-MONEY orders WILL be sent on balance %s at "
            "%s per trade; no loss cap; kill switch %s",
            settings.execution.live_balance_id,
            settings.execution.stake,
            settings.execution.kill_switch_path,
        )
    else:
        LOGGER.info(
            "[MODE] paper - local settlement only; no broker order is sent"
        )

    try:
        await client.connect()
        execution = _build_execution(
            settings,
            client,
            runtime,
            calibration=calibration,
            run_id=run_id,
            journals=journals,
            status=status,
            registry=registry,
        )
        await execution.start()
        feed = BridgeFeed(settings, client, registry=registry)
        feed.open()
        _apply_execution_metadata(run_payload, execution)
        session.write()
        LOGGER.info(
            "[START] run=%s asset=%s engine=%s mode=%s adapter=%s calibration=%s",
            run_id,
            settings.asset.symbol,
            lane.engine,
            settings.mode,
            run_payload["execution"].get("adapter"),
            settings.signal.calibration_path,
        )

        heartbeat_task = asyncio.create_task(
            _heartbeat_loop(
                settings,
                runtime,
                execution,
                feed,
                counters,
                status,
                run_id=run_id,
            )
        )
        worker_task = asyncio.create_task(
            _consume(
                settings,
                runtime,
                execution,
                feed,
                journals,
                status,
                counters,
                tick_store=tick_store,
                bar_size=bar_size,
            )
        )
        done, pending = await asyncio.wait(
            {worker_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        for task in done:
            with contextlib.suppress(asyncio.CancelledError):
                exception = task.exception()
                if exception is not None:
                    failed = True
                    LOGGER.error("Lane task failed: %s", exception)
    except (IQOptionError, SettingsError, ValueError) as exc:
        failed = True
        LOGGER.error("lane failed: %s", exc)
        status.event("run_error", detail=str(exc))
    finally:
        if heartbeat_task is not None:
            heartbeat_task.cancel()
        for task in (heartbeat_task, worker_task):
            if task is None:
                continue
            if not task.done():
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if feed is not None:
            feed.close()
        last_tick_time = runtime.last_tick_time
        if execution is not None:
            try:
                close_settlement = await execution.close(last_tick_time)
            except Exception:
                LOGGER.exception("execution shutdown failed")
                close_settlement = None
            if close_settlement is not None:
                key = "settlements" if close_settlement.settled else "unresolved"
                counters[key] += 1
        await client.close()
        archive = runtime.shutdown(
            last_tick_time if last_tick_time is not None else time.time()
        )
        tick_store.close()
        session.finish(
            failed=failed,
            archive=archive,
            readiness=_readiness_fields(runtime),
            extra={
                "tick_store": {
                    "root": str(settings.storage.tick_root),
                    "written": tick_store.written,
                    "skipped": tick_store.skipped,
                },
                "feed": feed.stats if feed is not None else {},
            },
            execution=execution,
            broker_journal=broker_journal_path(settings),
        )
        LOGGER.info(
            "[STOP] run=%s ticks=%s signals=%s trades=%s settlements=%s "
            "unresolved=%s archive=%s",
            run_id,
            counters.get("ticks", 0),
            counters.get("signals", 0),
            counters.get("trades", 0),
            counters.get("settlements", 0),
            counters.get("unresolved", 0),
            archive,
        )
        session.close()
    return 1 if failed else 0


def _run_check(settings: Settings) -> int:
    settings.validate_for_mode()
    lane = build_lane(settings)
    calibration = lane.calibration
    asset = settings.asset.symbol
    package = lane.package
    details = (
        f"package={package.version} scope={package.promotion_scope}"
        if package is not None
        else "package=none (rule/manual mode)"
    )
    floor = getattr(calibration, "payout_floor", None)
    floor_text = f" floor={float(floor):.4f}" if floor is not None else ""
    effective_min = int(settings.execution.min_payout)
    if floor is not None:
        effective_min = max(effective_min, int(round(float(floor) * 100)))
    adapter = (
        "paper"
        if settings.mode == "paper"
        else "blitz_live"
        if settings.mode == "live"
        else "blitz_demo"
    )
    print(
        "check ok: "
        f"run_mode={settings.mode} adapter={adapter} "
        f"engine={lane.engine} engine_mode={lane.mode} "
        f"asset={asset} active_id={settings.asset.active_id} "
        f"min_tick={tick_size(calibration, asset)}"
        f"{floor_text} min_payout={effective_min} "
        f"payout={settings.execution.payout} "
        f"kill_switch={settings.execution.kill_switch_path} "
        f"{details}"
    )
    if settings.mode == "demo":
        print(
            "warning: mode=demo places Blitz orders on the demo account; "
            "one open position, fixed stake, demo balance only"
        )
    return 0


def _discover_asset(settings: Settings, seconds: float) -> int:
    counts: Counter[str] = Counter()
    identities: dict[str, dict[str, Any]] = {}
    registry = AssetRegistry.load(default_registry_path(settings.repo_root))

    async def listen() -> None:
        client = IQClient(
            host=settings.bridge.host,
            port=settings.bridge.port,
            assets=registry,
        )
        await client.connect()
        try:
            subscription = client.subscribe_all()
            loop = asyncio.get_running_loop()
            deadline = loop.time() + seconds
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                event = await subscription.next(timeout=remaining)
                if event is None:
                    break
                key = str(event.active_id)
                counts[key] += 1
                if key not in identities:
                    identities[key] = {
                        field: event.payload[field]
                        for field in IDENTITY_FIELDS
                        if field in event.payload
                    }
        finally:
            await client.close()

    try:
        asyncio.run(listen())
    except IQOptionError as exc:
        print(f"asset discovery failed: {exc}")
        return 2

    if not counts:
        print("No candle-generated frames observed.")
        return 0
    for active_id, count in counts.most_common():
        print(
            f"active_id={active_id} count={count} "
            f"identity={json.dumps(identities.get(active_id, {}), sort_keys=True)}"
        )
    return 0


def _replay_payload(row: Mapping[str, Any]) -> tuple[Any, dict[str, Any]]:
    if "payload" in row:
        payload = dict(row["payload"])
        active_id = row.get("active_id", payload.get("active_id"))
    elif "msg" in row and isinstance(row["msg"], Mapping):
        payload = dict(row["msg"])
        active_id = payload.get("active_id")
    else:
        payload = dict(row)
        active_id = payload.get("active_id")
    if "received_at" not in payload:
        if "timestamp_ms" in payload:
            payload["received_at"] = float(payload["timestamp_ms"]) / 1000.0
        elif "timestamp" in payload:
            payload["received_at"] = float(payload["timestamp"])
    return active_id, payload


async def _run_replay_async(
    settings: Settings,
    *,
    input_path: Path,
    data_root: Path,
) -> int:
    data_root = data_root.resolve()
    storage = replace(
        settings.storage,
        data_root=data_root,
        run_root=data_root / "runs",
        ledger_root=data_root / "event_ledger",
    )
    settings = replace(settings, storage=storage, mode="paper")
    settings.validate_for_mode()
    lane = build_lane(settings)
    calibration = lane.calibration
    session = RunSession.open(
        settings,
        lane=lane,
        calibration=calibration,
        prefix="replay",
        include_ticks=True,
    )
    run_id = session.run_id
    journals = session.journals
    status = session.status
    runtime = SignalRuntime(
        settings,
        calibration,
        lane.trigger,
        candidate_ledger=session.ledger,
        run_id=run_id,
    )
    paper = PaperExecutionEngine(
        settings,
        runtime.state,
        run_id=run_id,
        trade_journal=journals.trades,
    )
    run_payload = session.payload
    session.write()
    counters = session.counters
    previous_price = 0.0
    last_tick_time: Optional[float] = None
    registry = AssetRegistry.load(default_registry_path(settings.repo_root))
    with input_path.open("r", encoding="utf-8") as source:
        for line in source:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            active_id, payload = _replay_payload(row)
            counters["received"] += 1
            try:
                tick = normalize_tick(
                    active_id,
                    payload,
                    registry=registry,
                    symbol=settings.asset.symbol,
                    expected_active_id=settings.asset.active_id,
                    sequence=counters["received"],
                    previous_price=previous_price,
                )
            except TickRejected as exc:
                counters[f"rejected_{exc.reason}"] += 1
                continue
            previous_price = tick.current_price
            tick_time = tick.timestamp_ms / 1000.0
            last_tick_time = tick_time
            counters["ticks"] += 1
            journals.ticks.write(
                {
                    "timestamp_ms": tick.timestamp_ms,
                    "asset": tick.asset,
                    "price": tick.current_price,
                    "sequence": tick.sequence,
                }
            )
            settlement = await paper.on_tick(tick_time, tick.current_price)
            if settlement is not None:
                counters["settlements"] += 1
                status.event(
                    "settlement",
                    trade=settlement.trade.trade_id if settlement.trade else None,
                    outcome=settlement.trade.outcome if settlement.trade else None,
                    profit=settlement.trade.profit if settlement.trade else None,
                )
            signal = runtime.on_tick(tick)
            if signal is None:
                continue
            counters["signals"] += 1
            journals.signals.write(_signal_row(signal))
            status.event(
                "signal",
                direction=signal.direction,
                setup=signal.setup_type,
                entry=signal.entry_price,
            )
            trade = await paper.on_signal(signal, tick_time, tick.current_price)
            if trade is not None:
                counters["trades"] += 1
    close_settlement = await paper.close(last_tick_time)
    if close_settlement is not None:
        counters["unresolved"] += 1
    archive = runtime.shutdown(
        last_tick_time if last_tick_time is not None else time.time(),
        finalize=False,
    )
    journals.close()
    session.finish(
        failed=False,
        archive=archive,
        readiness=_readiness_fields(runtime),
    )
    rejected = {
        key[len("rejected_"):]: value
        for key, value in counters.items()
        if key.startswith("rejected_")
    }
    print(
        "replay finished: "
        f"run={run_id} ticks={counters.get('ticks', 0)} "
        f"signals={counters.get('signals', 0)} trades={counters.get('trades', 0)} "
        f"settlements={counters.get('settlements', 0)} "
        f"unresolved={counters.get('unresolved', 0)} archive={archive}"
    )
    if rejected:
        print(
            "replay rejected: "
            + ", ".join(f"{reason}={count}" for reason, count in sorted(rejected.items()))
        )
    if counters.get("ticks", 0) == 0:
        print(
            "replay accepted no ticks. The fixture's active_id must resolve to "
            f"asset.symbol={settings.asset.symbol!r}; check the rejection reasons "
            "above and use a fixture captured for the configured asset."
        )
        session.close()
        return 1
    session.close()
    return 0


def _run_replay(
    settings: Settings,
    *,
    input_path: Path,
    data_root: Path,
) -> int:
    return asyncio.run(
        _run_replay_async(
            settings,
            input_path=input_path,
            data_root=data_root,
        )
    )


def _load(repo_root: Path, settings_path: str) -> Settings:
    return load_settings(settings_path, repo_root=repo_root)


def main(argv: Optional[Iterable[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command")

    paper = sub.add_parser(
        "paper", help="Run the configured lane: paper or demo"
    )
    paper.add_argument("--settings", default="settings.json")
    paper.add_argument("--no-tick-journal", action="store_true")
    paper.add_argument(
        "--i-understand-live",
        action="store_true",
        help="required to start when settings.mode is 'live'",
    )

    check = sub.add_parser("check", help="Validate paper settings and the selected engine")
    check.add_argument("--settings", default="settings.json")

    discover = sub.add_parser("asset-discover", help="List observed active_ids")
    discover.add_argument("--settings", default="settings.json")
    discover.add_argument("--seconds", type=float, default=30.0)

    replay = sub.add_parser("replay", help="Replay a JSONL tick fixture")
    replay.add_argument("--input", required=True)
    replay.add_argument("--data-root", required=True)
    replay.add_argument("--settings", default="settings.json")

    args_list = list(argv) if argv is not None else None
    args = parser.parse_args(args_list)
    if args.command is None:
        parser.print_help()
        return 2

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    warnings.filterwarnings("ignore", message=".*Trying to unpickle estimator.*")
    try:
        settings = _load(ROOT, args.settings)
    except SettingsError as exc:
        LOGGER.error("settings error: %s", exc)
        return 2

    if args.command == "paper":
        if settings.mode == "live" and not getattr(args, "i_understand_live", False):
            LOGGER.error(
                "settings.mode is 'live' but --i-understand-live was not "
                "passed; refusing to start real-money trading"
            )
            return 2
        try:
            return asyncio.run(
                _run_paper_async(settings, include_ticks=not args.no_tick_journal)
            )
        except KeyboardInterrupt:
            LOGGER.info("Paper runner stopped.")
            return 0
        except IQOptionError as exc:
            LOGGER.error("paper lane cannot start: %s", exc)
            return 1
        except (SettingsError, ValueError) as exc:
            LOGGER.error("paper error: %s", exc)
            return 2
    if args.command == "check":
        try:
            return _run_check(settings)
        except (SettingsError, ValueError) as exc:
            LOGGER.error("paper check failed: %s", exc)
            return 2
    if args.command == "asset-discover":
        try:
            return _discover_asset(settings, args.seconds)
        except SettingsError as exc:
            LOGGER.error("asset discovery error: %s", exc)
            return 2
    if args.command == "replay":
        try:
            return _run_replay(
                settings,
                input_path=Path(args.input),
                data_root=Path(args.data_root),
            )
        except (SettingsError, ValueError, OSError) as exc:
            LOGGER.error("replay error: %s", exc)
            return 2
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
