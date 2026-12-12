"""IQ Option paper runner.

Commands:
  paper          Start the receiver, event runtime, and paper execution.
  check          Validate settings, calibration, and the trained package.
  asset-discover Listen for active_ids and print observed identities.
  replay         Feed a JSONL tick fixture through the paper runtime.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import logging
import time
import warnings
from collections import Counter
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from components import receiver
from iqoption_bot.engines.execution.paper import PaperExecutionEngine
from iqoption_bot.engines.market.feed import ReceiverFeed
from iqoption_bot.engines.market.ticks import TickRejected, normalize_tick
from iqoption_bot.engines.signal.calibration import resolve_calibration
from iqoption_bot.engines.signal.packages import resolve_trained_package
from iqoption_bot.engines.signal.runtime import EventSignalRuntime
from iqoption_bot.engines.storage.candidates import build_candidate_ledger
from iqoption_bot.engines.storage.journals import RunJournals
from iqoption_bot.engines.storage.runs import RunStore
from iqoption_bot.engines.telemetry.status import StatusReporter
from iqoption_bot.settings import Settings, SettingsError, load_settings
from pocket_core.contracts import Signal

ROOT = Path(__file__).resolve().parent
LOGGER = logging.getLogger("iqoption_bot")
PAPER_CORE_COMMIT = "source_commit"


def _new_run_id(asset: str, prefix: str = "paper") -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    raw = f"{stamp}-{prefix}-{asset}"
    return "".join(char if char.isalnum() or char in "-_." else "_" for char in raw)


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    digest.update(path.read_bytes())
    return digest.hexdigest()


def _pocket_core_info(settings: Settings) -> dict[str, Any]:
    path = settings.repo_root / "pocket_core" / "SYNC_MANIFEST.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return {
        "source_commit": payload.get("source_commit"),
        "source_dirty": payload.get("source_dirty"),
        "concepts_version": payload.get("concepts_version"),
    }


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


def _run_metadata(
    settings: Settings,
    *,
    run_id: str,
    calibration,
    package,
) -> dict[str, Any]:
    calibration_path = settings.resolve(settings.signal.calibration_path)
    return {
        "run_id": run_id,
        "mode": "paper",
        "status": "starting",
        "started_at": _iso_now(),
        "asset": {
            "active_id": settings.asset.active_id,
            "pocket_asset": settings.asset.pocket_asset,
            "display_name": settings.asset.display_name,
        },
        "settings": settings.to_dict(),
        "calibration": {
            "path": str(calibration_path),
            "sha256": _file_hash(calibration_path),
            "sources": list(calibration.sources),
        },
        "package": {
            "manifest": str(package.manifest_path),
            "artifact_path": str(package.artifact_path),
            "version": package.version,
            "promotion_scope": package.promotion_scope,
        },
        "pocket_core": _pocket_core_info(settings),
    }


def _readiness_fields(runtime: EventSignalRuntime) -> dict[str, Any]:
    readiness = runtime.readiness or {}
    return {
        "snapshot_ready": readiness.get("snapshot_ready"),
        "market_ready": readiness.get("market_ready"),
        "tick_profiles_ready": readiness.get("tick_profiles_ready"),
        "hour_control_ready": readiness.get("hour_control_ready"),
        "hour_edges_ready": readiness.get("hour_edges_ready"),
        "warmup_reason": readiness.get("warmup_reason"),
    }


def _heartbeat_payload(
    settings: Settings,
    runtime: EventSignalRuntime,
    paper: PaperExecutionEngine,
    feed: ReceiverFeed,
    counters: Mapping[str, int],
    *,
    run_id: str,
    status: str,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "run_id": run_id,
        "status": status,
        "mode": settings.mode,
        "asset": settings.asset.pocket_asset,
        "active_id": settings.asset.active_id,
        "ticks": counters.get("ticks", 0),
        "signals": counters.get("signals", 0),
        "trades": counters.get("trades", 0),
        "settlements": counters.get("settlements", 0),
        "stale_ticks": runtime.stale_tick_count,
        "active_trade": bool(paper.active_trade),
        "feed": feed.stats,
        "updated_at": _iso_now(),
    }
    payload.update(_readiness_fields(runtime))
    return payload


async def _heartbeat_loop(
    settings: Settings,
    runtime: EventSignalRuntime,
    paper: PaperExecutionEngine,
    feed: ReceiverFeed,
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
                paper,
                feed,
                counters,
                run_id=run_id,
                status="running",
            )
        )


async def _consume(
    settings: Settings,
    runtime: EventSignalRuntime,
    paper: PaperExecutionEngine,
    feed: ReceiverFeed,
    journals: RunJournals,
    status: StatusReporter,
    counters: dict[str, int],
) -> None:
    consecutive_errors = 0
    while True:
        tick = await feed.next_tick()
        if tick is None:
            continue
        tick_time = tick.timestamp_ms / 1000.0
        counters["ticks"] += 1
        if journals.ticks is not None:
            journals.ticks.write(
                {
                    "timestamp_ms": tick.timestamp_ms,
                    "asset": tick.asset,
                    "price": tick.current_price,
                    "sequence": tick.sequence,
                }
            )
        settlement = paper.on_tick(tick_time, tick.current_price)
        if settlement is not None and settlement.trade is not None:
            counters["settlements"] += 1
            status.event(
                "SETTLEMENT",
                trade=settlement.trade.trade_id,
                outcome=settlement.trade.outcome,
                status=settlement.trade.status,
                profit=settlement.trade.profit,
                late=settlement.trade.late_seconds,
            )
        try:
            signal = runtime.on_tick(tick)
            consecutive_errors = 0
        except Exception:
            consecutive_errors += 1
            LOGGER.exception("Runtime tick failed")
            status.event("RUNTIME_ERROR", count=consecutive_errors)
            if consecutive_errors >= 3:
                raise RuntimeError("halting paper mode after repeated runtime errors")
            continue
        if signal is None:
            continue
        counters["signals"] += 1
        journals.signals.write(_signal_row(signal))
        status.event(
            "SIGNAL",
            direction=signal.direction,
            setup=signal.setup_type,
            confidence=signal.confidence,
            entry=signal.entry_price,
        )
        trade = paper.on_signal(signal, tick_time, tick.current_price)
        if trade is None:
            status.event("PAPER_SKIP", reason="open_trade_or_expired")
            continue
        counters["trades"] += 1
        status.event(
            "PAPER",
            trade=trade.trade_id,
            direction=trade.direction,
            entry=trade.entry_price,
            expiry=trade.expiry_time,
            stake=trade.stake,
            payout=trade.payout,
        )


async def _run_paper_async(
    settings: Settings,
    *,
    include_ticks: bool,
) -> int:
    settings.validate_for_paper()
    calibration = resolve_calibration(settings)
    package = resolve_trained_package(settings, calibration)
    run_id = _new_run_id(settings.asset.pocket_asset)
    run_store = RunStore(settings.storage.run_root, run_id)
    settings_hash = settings.settings_hash()
    journals = RunJournals(run_store.run_dir, include_ticks=include_ticks)
    ledger = build_candidate_ledger(
        settings,
        run_id=run_id,
        settings_hash=settings_hash,
    )
    runtime = EventSignalRuntime(
        settings,
        calibration,
        candidate_ledger=ledger,
        run_id=run_id,
    )
    paper = PaperExecutionEngine(
        settings,
        runtime.state,
        run_id=run_id,
        trade_journal=journals.trades,
    )
    feed = ReceiverFeed(settings)
    status = StatusReporter(run_store, LOGGER)
    counters: Counter[str] = Counter()
    run_payload = _run_metadata(
        settings,
        run_id=run_id,
        calibration=calibration,
        package=package,
    )
    run_store.write_run(run_payload)
    LOGGER.info(
        "[START] run=%s asset=%s package=%s calibration=%s",
        run_id,
        settings.asset.pocket_asset,
        package.version,
        settings.signal.calibration_path,
    )

    receiver_logger = logging.getLogger("iqoption_receiver")
    previous_level = receiver_logger.level
    receiver_logger.setLevel(logging.WARNING)
    feed.install()
    receiver_task = asyncio.create_task(
        receiver.serve(settings.receiver.host, settings.receiver.port)
    )
    heartbeat_task = asyncio.create_task(
        _heartbeat_loop(
            settings,
            runtime,
            paper,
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
            paper,
            feed,
            journals,
            status,
            counters,
        )
    )
    last_tick_time: Optional[float] = None
    failed = False
    try:
        done, pending = await asyncio.wait(
            {receiver_task, worker_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        for task in done:
            with contextlib.suppress(asyncio.CancelledError):
                exception = task.exception()
                if exception is not None:
                    failed = True
                    LOGGER.error("Paper task failed: %s", exception)
    finally:
        heartbeat_task.cancel()
        for task in (receiver_task, heartbeat_task, worker_task):
            if not task.done():
                task.cancel()
        for task in (receiver_task, heartbeat_task, worker_task):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        feed.close()
        receiver_logger.setLevel(previous_level)
        last_tick_time = runtime.last_tick_time
        close_settlement = paper.close(last_tick_time)
        if close_settlement is not None:
            counters["unresolved"] += 1
        archive = runtime.shutdown(
            last_tick_time if last_tick_time is not None else time.time()
        )
        journals.close()
        run_payload.update(
            {
                "status": "finished",
                "finished_at": _iso_now(),
                "session_archive": str(archive) if archive is not None else None,
                "counters": dict(counters),
                "feed": feed.stats,
                "readiness": _readiness_fields(runtime),
            }
        )
        run_store.write_run(run_payload)
        LOGGER.info(
            "[STOP] run=%s ticks=%s signals=%s trades=%s settlements=%s archive=%s",
            run_id,
            counters.get("ticks", 0),
            counters.get("signals", 0),
            counters.get("trades", 0),
            counters.get("settlements", 0),
            archive,
        )
    return 1 if failed else 0


def _run_check(settings: Settings) -> int:
    settings.validate_for_paper()
    calibration = resolve_calibration(settings)
    package = resolve_trained_package(settings, calibration)
    asset = settings.asset.pocket_asset
    print(
        "paper check ok: "
        f"asset={asset} active_id={settings.asset.active_id} "
        f"min_tick={calibration.min_tick_size(asset)} "
        f"pip={calibration.pip_size(asset)} "
        f"package={package.version} scope={package.promotion_scope}"
    )
    return 0


def _discover_asset(settings: Settings, seconds: float) -> int:
    counts: Counter[str] = Counter()
    identities: dict[str, dict[str, Any]] = {}

    def sink(active_id: Any, payload: dict[str, Any]) -> None:
        key = str(active_id)
        counts[key] += 1
        if key not in identities:
            identities[key] = {
                field: payload[field]
                for field in receiver.IDENTITY_FIELDS
                if field in payload
            }

    receiver_logger = logging.getLogger("iqoption_receiver")
    previous_level = receiver_logger.level
    receiver_logger.setLevel(logging.WARNING)
    receiver.set_tick_sink(sink)

    async def listen() -> None:
        task = asyncio.create_task(
            receiver.serve(settings.receiver.host, settings.receiver.port)
        )
        try:
            await asyncio.sleep(seconds)
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    try:
        asyncio.run(listen())
    finally:
        receiver.set_tick_sink(None)
        receiver_logger.setLevel(previous_level)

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


def _run_replay(
    settings: Settings,
    *,
    input_path: Path,
    data_root: Path,
) -> int:
    settings.validate_for_paper()
    data_root = data_root.resolve()
    storage = replace(
        settings.storage,
        data_root=data_root,
        run_root=data_root / "runs",
        ledger_root=data_root / "event_ledger",
        chain_root=data_root / "event_memory",
    )
    settings = replace(settings, storage=storage)
    calibration = resolve_calibration(settings)
    package = resolve_trained_package(settings, calibration)
    run_id = _new_run_id(settings.asset.pocket_asset, prefix="replay")
    run_store = RunStore(settings.storage.run_root, run_id)
    journals = RunJournals(run_store.run_dir, include_ticks=True)
    ledger = build_candidate_ledger(
        settings,
        run_id=run_id,
        settings_hash=settings.settings_hash(),
    )
    runtime = EventSignalRuntime(
        settings,
        calibration,
        candidate_ledger=ledger,
        run_id=run_id,
    )
    paper = PaperExecutionEngine(
        settings,
        runtime.state,
        run_id=run_id,
        trade_journal=journals.trades,
    )
    run_payload = _run_metadata(
        settings,
        run_id=run_id,
        calibration=calibration,
        package=package,
    )
    run_store.write_run(run_payload)
    counters = Counter()
    previous_price = 0.0
    last_tick_time: Optional[float] = None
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
                    expected_active_id=settings.asset.active_id,
                    pocket_asset=settings.asset.pocket_asset,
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
            settlement = paper.on_tick(tick_time, tick.current_price)
            if settlement is not None:
                counters["settlements"] += 1
            signal = runtime.on_tick(tick)
            if signal is None:
                continue
            counters["signals"] += 1
            journals.signals.write(_signal_row(signal))
            trade = paper.on_signal(signal, tick_time, tick.current_price)
            if trade is not None:
                counters["trades"] += 1
    close_settlement = paper.close(last_tick_time)
    if close_settlement is not None:
        counters["unresolved"] += 1
    archive = runtime.shutdown(
        last_tick_time if last_tick_time is not None else time.time(),
        finalize=False,
    )
    journals.close()
    run_payload.update(
        {
            "status": "finished",
            "finished_at": _iso_now(),
            "session_archive": str(archive) if archive is not None else None,
            "counters": dict(counters),
            "readiness": _readiness_fields(runtime),
        }
    )
    run_store.write_run(run_payload)
    print(
        "replay finished: "
        f"run={run_id} ticks={counters.get('ticks', 0)} "
        f"signals={counters.get('signals', 0)} trades={counters.get('trades', 0)} "
        f"settlements={counters.get('settlements', 0)} "
        f"unresolved={counters.get('unresolved', 0)} archive={archive}"
    )
    return 0


def _load(repo_root: Path, settings_path: str) -> Settings:
    return load_settings(settings_path, repo_root=repo_root)


def main(argv: Optional[Iterable[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command")

    paper = sub.add_parser("paper", help="Run the paper lane")
    paper.add_argument("--settings", default="settings.json")
    paper.add_argument("--no-tick-journal", action="store_true")

    check = sub.add_parser("check", help="Validate paper settings and package")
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
        try:
            return asyncio.run(
                _run_paper_async(settings, include_ticks=not args.no_tick_journal)
            )
        except KeyboardInterrupt:
            LOGGER.info("Paper runner stopped.")
            return 0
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
