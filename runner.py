"""IQ Option runner.

Commands:
  <account>                    Normal trading for a named account (demo/live).
  <account> --paper            Local paper settlement using the account's risk.
  <account> --signal-only      Journal signals/risk only; no orders.
  check <account> [--test]     Validate settings, calibration, executor, and engine.
  asset-discover <account>     Listen for active_ids and print observed identities.
  replay <account> ...         Feed a JSONL tick fixture through the paper runtime.

``--test`` selects the local untracked settings.test.json sandbox for every
runner command. Accounts are declared under ``settings.json``'s ``accounts``.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import signal
import sys
import threading
import time
import warnings
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterable, Mapping, Optional

from engines.execution.payout_log import PayoutLogger
from engines.execution.blitz import BlitzExecutionEngine
from engines.execution.live_ledger import LiveDayLedger
from engines.execution.paper import PaperExecutionEngine
from engines.execution.portfolio import Portfolio
from engines.execution.signal_only import SignalOnlyExecution
from engines.data.bars import BarAggregator, bar_close_ticks, bar_size_from_grid
from engines.market.assets import AssetRegistry, default_registry_path
from engines.market.feed import BridgeFeed
from engines.market.ticks import TickRejected, normalize_tick
from engines.risk.stake import build_stake_policy, max_stake_limit
from engines.runtime.runner_control import (
    CollectionLease,
    clear_account_stop,
    pending_stop_reason,
    register_active_runner,
    stop_paths,
    unregister_active_runner,
    update_active_runner,
)
from engines.runtime.daemon_service import ensure_daemon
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
from engines.storage.ticks import TickStore, recent_live_candles
from engines.telemetry.operator import SessionStats, build_operator_status
from engines.telemetry.status import StatusReporter
from iqoption_api import IQClient, IQOptionError, OrderLimits
from iqoption_api.transport import ensure_port_available
from iqoption_api.ticks import IDENTITY_FIELDS
from settings import Settings, SettingsError, available_accounts, load_settings
from engines.contracts import Signal

ROOT = Path(__file__).resolve().parent
LOGGER = logging.getLogger("iqoption_bot")

#: Feed health. A silent feed is never fatal: the runner waits, and when the
#: market is open and flat it asks the extension to reload the owning page.
FEED_GAP_WARN_SECONDS = 15.0
FEED_WARN_SECONDS = 90.0
FEED_RELOAD_SECONDS = 120.0
FEED_RELOAD_COOLDOWN_SECONDS = 300.0
FEED_MAX_RELOADS = 3
# Kept as legacy threshold aliases for callers/tests that reference them.
FEED_ACTIVE_STOP_SECONDS = 180.0
FEED_STOP_SECONDS = 300.0


class StopController:
    """One shutdown request shared by every lane and watchdog.

    A signal handler sets an event instead of letting asyncio cancel the main
    task, so the shutdown block still runs its awaits: broker settlement waits,
    journal flushes, and the report are not interrupted by Ctrl+C.
    """

    def __init__(self) -> None:
        self.event = asyncio.Event()
        self.reason = "finished"
        self.interrupts = 0
        self._old: dict[int, Any] = {}
        self._installed = False

    def install(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            return
        for number in (signal.SIGINT, signal.SIGTERM):
            try:
                self._old[number] = signal.getsignal(number)
                signal.signal(number, self._handle)
            except (ValueError, OSError):
                pass
        self._installed = True

    def restore(self) -> None:
        if not self._installed:
            return
        for number, handler in self._old.items():
            try:
                signal.signal(number, handler)
            except (ValueError, OSError):
                pass
        self._installed = False

    def request(self, reason: str) -> None:
        if self.event.is_set():
            return
        self.reason = reason
        LOGGER.warning("shutdown requested: %s", reason)
        self.event.set()

    def _handle(self, number: int, frame: Any) -> None:
        self.interrupts += 1
        if self.interrupts > 1:
            LOGGER.warning("second interrupt: forcing exit")
            raise KeyboardInterrupt
        self.request("ctrl_c" if number == signal.SIGINT else "sigterm")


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
    warmup_fn = getattr(runtime, "warmup_status", None)
    if callable(warmup_fn):
        warmup = dict(warmup_fn())
        return {
            "snapshot_ready": warmup.get("snapshot_ready"),
            "market_ready": warmup.get("market_ready"),
            "tick_profiles_ready": warmup.get("tick_profiles_ready"),
            "structure_ready": warmup.get("structure_ready"),
            "hour_control_ready": warmup.get("hour_control_ready"),
            "hour_edges_ready": warmup.get("hour_edges_ready"),
            "warmup_reason": warmup.get("warmup_reason"),
            "completed_candles": warmup.get("completed_candles"),
            "required_candles": warmup.get("required_candles"),
            "covered_candles": warmup.get("covered_candles"),
            "required_covered_candles": warmup.get("required_covered_candles"),
            "forming_ticks": warmup.get("forming_ticks"),
            "warmup_eta_seconds": warmup.get("eta_seconds"),
            "warmup_last_error": warmup.get("last_error"),
        }
    readiness = runtime.readiness or {}
    return {
        "snapshot_ready": readiness.get("snapshot_ready"),
        "market_ready": readiness.get("market_ready"),
        "tick_profiles_ready": readiness.get("tick_profiles_ready"),
        "hour_control_ready": readiness.get("hour_control_ready"),
        "hour_edges_ready": readiness.get("hour_edges_ready"),
        "warmup_reason": readiness.get("warmup_reason"),
    }


def _account_stake_policy(settings: Settings) -> Optional[Any]:
    """Build one shared stake policy when martingale tracks the whole account."""

    martingale_settings = getattr(settings.execution, "martingale", None)
    if (
        martingale_settings is not None
        and martingale_settings.enabled
        and str(getattr(martingale_settings, "scope", "lane")).lower() == "account"
    ):
        return build_stake_policy(settings)
    return None


def _lane_schedule(lane: Any) -> Any:
    """Best-effort schedule lookup for both real lanes and test doubles."""

    plan = getattr(lane, "plan", None)
    settings = getattr(plan, "settings", None)
    asset = getattr(settings, "asset", None)
    return getattr(asset, "schedule", None)


def _apply_execution_metadata(
    run_payload: dict[str, Any], execution: Any
) -> None:
    block = run_payload.setdefault("execution", {})
    block.update(execution_fields(execution))
    min_payout = getattr(execution, "min_payout", None)
    if min_payout is not None:
        block["min_payout"] = int(min_payout)


@dataclass
class LanePlan:
    """One asset, its signal engine, and that asset's settings view."""

    settings: Settings
    lane: Any
    calibration: Any

    @property
    def symbol(self) -> str:
        return self.settings.asset.symbol


@dataclass
class _Lane:
    """Runtime objects owned by one lane."""

    plan: LanePlan
    runtime: SignalRuntime
    execution: Any
    feed: Any
    tick_store: TickStore
    counters: Counter = field(default_factory=Counter)
    bar_size: Optional[int] = None
    last_tick_time: Optional[float] = None
    failed: bool = False
    seeded_candles: int = 0
    seed_source: str = "none"
    history_asset: str = ""
    #: Set by the heartbeat when this lane's feed has gone quiet. The lane simply
    #: cannot signal; it never stops the other lanes.
    stalled: bool = False
    feed_waiting: bool = False
    reload_attempts: int = 0
    last_reload_at: Optional[float] = None
    needs_manual_recovery: bool = False
    pending_reload_id: Optional[Any] = None
    reload_requested_at: Optional[float] = None
    last_reload_ack_ok: Optional[bool] = None
    last_reload_ack_at: Optional[float] = None
    last_reload_error: Optional[str] = None
    session_stats: Optional[SessionStats] = None


@dataclass
class _Collector:
    """A collect-only lane: raw live ticks to the shared tick store, no orders."""

    lane: Any
    symbol: str
    feed: BridgeFeed
    tick_store: TickStore
    active_id: Optional[int] = None
    counters: Counter = field(default_factory=Counter)
    failed: bool = False
    error: str = ""
    last_tick_time: Optional[float] = None
    last_tick_wall_time: Optional[float] = None


def _collector_payload(collector: _Collector, *, now: float) -> dict[str, Any]:
    schedule = getattr(getattr(collector.lane, "asset", None), "schedule", None)
    market_open = schedule.is_open(now) if schedule is not None else True
    age = (
        round(max(0.0, now - collector.last_tick_wall_time), 1)
        if collector.last_tick_wall_time is not None
        else None
    )
    tick_lease = getattr(collector.tick_store, "lease", None)
    is_leader = True if tick_lease is None else bool(getattr(tick_lease, "is_leader", False))
    if collector.failed:
        status = "failed"
    elif not market_open:
        status = "market_closed"
    elif not is_leader:
        status = "standby"
    elif collector.counters.get("ticks", 0) > 0:
        status = "collecting"
    else:
        status = "waiting"
    return {
        "symbol": collector.symbol,
        "active_id": collector.active_id,
        "status": status,
        "leader": is_leader,
        "market_open": bool(market_open),
        "ticks": int(collector.counters.get("ticks", 0) or 0),
        "written": int(getattr(collector.tick_store, "written", 0) or 0),
        "skipped": int(getattr(collector.tick_store, "skipped", 0) or 0),
        "last_tick_age_seconds": age,
        "failed": bool(collector.failed),
        "error": collector.error or None,
        "provenance": "live",
    }


async def _open_collector(
    lane: Any,
    *,
    settings: Settings,
    client: IQClient,
    registry: AssetRegistry,
    lease: Optional[CollectionLease] = None,
) -> _Collector:
    view = settings.with_lane(lane.symbol)
    feed = BridgeFeed(view, client, registry=registry)
    feed.open()
    entry = registry.find(lane.symbol)
    active_id = view.asset.active_id
    if active_id is None and entry is not None:
        active_id = entry.active_id
    if active_id is not None:
        try:
            active_id = int(active_id)
        except (TypeError, ValueError):
            active_id = None
    return _Collector(
        lane=lane,
        symbol=lane.symbol,
        feed=feed,
        tick_store=TickStore(
            settings.storage.tick_root,
            lane.symbol,
            lease=lease,
            write_enabled=not bool(getattr(client, "daemon_hosted", False)),
        ),
        active_id=active_id,
    )


async def _collector_worker(
    collector: _Collector,
    status: StatusReporter,
    *,
    stop: Optional[StopController] = None,
) -> None:
    try:
        while True:
            if stop is not None:
                raw, stopped = await _next_tick_or_stop(collector.feed, stop)
                if stopped:
                    return
            else:
                raw = await collector.feed.next_tick()
            if raw is None:
                continue
            collector.counters["ticks"] += 1
            collector.last_tick_time = raw.timestamp_ms / 1000.0
            collector.last_tick_wall_time = time.time()
            collector.tick_store.record(raw)
    except asyncio.CancelledError:
        current = asyncio.current_task()
        cancelling = getattr(current, "cancelling", None)
        if cancelling is not None and cancelling() > 0:
            raise
    except Exception as exc:
        collector.failed = True
        collector.error = str(exc)
        LOGGER.error("[COLLECTOR] %s stopped: %s", collector.symbol, exc)
        status.event("collector_failed", asset=collector.symbol, detail=str(exc))


async def _open_lane(
    plan: LanePlan,
    *,
    settings: Settings,
    client: IQClient,
    registry: AssetRegistry,
    session: Any,
    portfolio: Any,
    journals: RunJournals,
    status: StatusReporter,
    run_id: str,
    lease: Optional[CollectionLease] = None,
    stake_policy: Optional[Any] = None,
) -> _Lane:
    """Build one lane: runtime, seeded candles, execution engine, tick feed."""

    view = plan.settings
    runtime = SignalRuntime(
        view,
        plan.calibration,
        plan.lane.trigger,
        candidate_ledger=session.ledger_for(plan.symbol),
        decision_journal=session.decision_journal_for(plan.symbol),
        run_id=run_id,
    )
    entry = registry.find(view.asset.symbol)
    history_asset = entry.name if entry is not None else view.asset.symbol
    warm_now = time.time()
    recent_live = recent_live_candles(
        settings.storage.tick_root,
        view.asset.symbol,
        now=warm_now,
        count=8,
        size=60,
    )
    seed_source = "none"
    seeded: list[Any] = []
    if recent_live and runtime.seed_live_history(recent_live, now=warm_now):
        seeded = list(recent_live)
        seed_source = "live_tick_store"
        LOGGER.info(
            "warm-started %s from %d recent live tick-store candles; warm-up skipped",
            view.asset.symbol,
            len(seeded),
        )
    else:
        seeded = read_candles(
            history_candles_path(settings.storage.history_root, history_asset, 60),
            size=60,
            limit=75,
        )
        if seeded:
            runtime.seed_candles(seeded, now=warm_now)
            seed_source = "broker_seed"
            LOGGER.info(
                "seeded %d broker candles for %s; tick profiles remain live",
                len(seeded),
                view.asset.symbol,
            )
    if getattr(view.execution, "signal_only", False) and float(runtime.state.payout_rate or 0.0) <= 0:
        fallback_payout = float(
            getattr(plan.calibration, "payout_floor", 0.0)
            or getattr(view.execution, "payout", 0.0)
            or 0.86
        )
        runtime.set_payout(fallback_payout)
    execution = _build_execution(
        view,
        client,
        runtime,
        calibration=plan.calibration,
        run_id=run_id,
        journals=journals,
        status=status,
        registry=registry,
        portfolio=portfolio,
        stake_policy=stake_policy,
    )
    await execution.start()
    feed = BridgeFeed(view, client, registry=registry)
    feed.open()
    grid = _observation_grid(plan)
    return _Lane(
        plan=plan,
        runtime=runtime,
        execution=execution,
        feed=feed,
        tick_store=TickStore(
            settings.storage.tick_root,
            view.asset.symbol,
            lease=lease,
            write_enabled=not bool(getattr(client, "daemon_hosted", False)),
        ),
        bar_size=bar_size_from_grid(grid),
        seeded_candles=len(seeded),
        seed_source=seed_source,
        history_asset=history_asset,
    )


async def _lane_worker(
    lane: _Lane,
    settings: Settings,
    journals: RunJournals,
    status: StatusReporter,
    stop: Optional[StopController] = None,
) -> None:
    """Run one lane. A lane that dies is recorded, the others keep trading."""

    try:
        await _consume(
            lane.plan.settings,
            lane.runtime,
            lane.execution,
            lane.feed,
            journals,
            status,
            lane.counters,
            tick_store=lane.tick_store,
            bar_size=lane.bar_size,
            stop=stop,
            lane=lane,
        )
    except asyncio.CancelledError:
        # A cancelled task is a shutdown, not a lane event. A feed that ends by
        # raising CancelledError is simply out of ticks.
        current = asyncio.current_task()
        cancelling = getattr(current, "cancelling", None)
        if cancelling is not None and cancelling() > 0:
            raise
        LOGGER.info("[LANE] %s ended", lane.plan.symbol)
    except Exception as exc:
        lane.failed = True
        LOGGER.error("[LANE] %s stopped: %s", lane.plan.symbol, exc)
        status.event("lane_failed", asset=lane.plan.symbol, detail=str(exc))


def _calibration_label(settings: Settings) -> str:
    path = getattr(settings.signal, "calibration_path", None)
    if path is not None:
        return Path(path).name
    return f"inline:{getattr(settings.signal, 'signal_set', '')}"


def _build_plans(settings: Settings) -> list[LanePlan]:
    """Build the lane for every configured asset. Fails closed on any lane."""

    plans: list[LanePlan] = []
    for lane in settings.lanes:
        if bool(getattr(lane, "collect_only", False)):
            continue
        view = settings.with_lane(lane.symbol)
        built = build_lane(view)
        plans.append(
            LanePlan(settings=view, lane=built, calibration=built.calibration)
        )
    engines = sorted({plan.lane.engine for plan in plans})
    if len(engines) > 1:
        LOGGER.warning(
            "[LANES] mixed signal engines %s share one candidate ledger; the "
            "ledger records the primary lane's feature schema",
            engines,
        )
    return plans


def _observation_grid(plan: LanePlan) -> str:
    package = plan.lane.package
    if package is None:
        trigger_grid = getattr(
            getattr(plan.lane, "trigger", None), "observation_grid", None
        )
        if trigger_grid:
            return str(trigger_grid)
        return "tick"
    return str(getattr(package, "observation_grid", "tick"))


def _final_lane_blocks(
    lanes: Iterable[_Lane],
    run_payload: Mapping[str, Any],
    archives: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Merge each lane's closing state into the block recorded at startup.

    The startup block carries the asset, engine, calibration, package, grid, and
    seed. The closing block carries counters, feed stats, readiness, and failure
    state. `run.json` must keep both: replacing the array silently dropped the
    provenance a report needs.
    """

    recorded = {
        str(block.get("symbol")): block
        for block in (run_payload.get("lanes") or [])
        if isinstance(block, dict)
    }
    blocks: list[dict[str, Any]] = []
    for lane in lanes:
        block = {
            key: value
            for key, value in recorded.get(lane.plan.symbol, {}).items()
        }
        block.update(
            {
                "symbol": lane.plan.symbol,
                "failed": lane.failed,
                "stalled": bool(getattr(lane, "stalled", False)),
                "archive": archives.get(lane.plan.symbol),
                "counters": dict(lane.counters),
                "observation_grid": _observation_grid(lane.plan),
                "tick_store": {
                    "written": lane.tick_store.written,
                    "skipped": lane.tick_store.skipped,
                },
                "feed": lane.feed.stats,
                "rejection": getattr(getattr(lane.runtime, "trigger", None), "last_rejection", None),
                "pipeline": dict(getattr(lane.runtime.state, "pipeline", {}) or {}),
                "event_funnel": dict(
                    getattr(lane.runtime.state, "event_funnel", {}) or {}
                ),
                **_readiness_fields(lane.runtime),
            }
        )
        block.setdefault("signal", {})
        block["signal"]["observation_grid"] = _observation_grid(lane.plan)
        blocks.append(block)
    return blocks


def _heartbeat_payload(
    settings: Settings,
    lanes: Iterable[_Lane],
    *,
    run_id: str,
    status: str,
    portfolio: Optional[Any] = None,
    started_at: Optional[float] = None,
    collectors: Optional[Iterable[_Collector]] = None,
    lease: Optional[CollectionLease] = None,
) -> dict[str, Any]:
    lanes = list(lanes)
    totals = Counter()
    for lane in lanes:
        for key, value in lane.counters.items():
            totals[key] += value
    payload: dict[str, Any] = {
        "run_id": run_id,
        "status": status,
        "mode": settings.mode,
        "pid": os.getpid(),
        "port": int(getattr(getattr(settings, "bridge", None), "port", 0) or 0),
        "account_name": getattr(settings, "account_name", ""),
        "account_kind": getattr(settings, "account_kind", ""),
        "signal_set": getattr(settings, "signal_set_name", ""),
        "signal_mode": getattr(getattr(settings, "signal", None), "mode", ""),
        "stake_mode": getattr(getattr(settings, "execution", None), "stake_mode", ""),
        "lane_set_name": getattr(settings, "lane_set_name", None),
        "lane_set": getattr(settings, "lane_set_name", None),
        "lane_set_path": (
            str(settings.lane_set_path)
            if getattr(settings, "lane_set_path", None) is not None
            else None
        ),
        "lane_set_sha256": getattr(settings, "lane_set_sha256", None),
        "lane_selection_source": getattr(settings, "lane_selection_source", "catalog"),
        "excluded_lanes": list(getattr(settings, "excluded_lanes", ()) or ()),
        "lanes_selected": [lane.asset.symbol for lane in getattr(settings, "lanes", ())],
        "configured_max_open_trades": int(
            getattr(
                settings,
                "configured_max_open_trades",
                getattr(getattr(settings, "execution", None), "max_open_trades", 0),
            )
            or 0
        ),
        "started_at": round(float(started_at if started_at is not None else time.time()), 3),
        "asset": settings.asset.symbol,
        "assets": list(settings.symbols),
        "active_id": settings.asset.active_id,
        "ticks": totals.get("ticks", 0),
        "signals": totals.get("signals", 0),
        "trades": totals.get("trades", 0),
        "settlements": totals.get("settlements", 0),
        "unresolved": totals.get("unresolved", 0),
        "stale_ticks": sum(lane.runtime.stale_tick_count for lane in lanes),
        "active_trade": any(
            bool(getattr(lane.execution, "active_trade", None)) for lane in lanes
        ),
        "payout": getattr(lanes[0].runtime.state, "payout_rate", None) if lanes else None,
        "updated_at": iso_now(),
    }
    now = time.time()
    payload["lanes"] = [
        {
            "symbol": lane.plan.symbol,
            "collect_only": False,
            "failed": lane.failed,
            "stalled": bool(getattr(lane, "stalled", False)),
            "feed_state": (
                "needs_manual_recovery"
                if bool(getattr(lane, "needs_manual_recovery", False))
                else "waiting_for_feed"
                if bool(getattr(lane, "feed_waiting", False))
                else "running"
            ),
            "reload_attempts": int(getattr(lane, "reload_attempts", 0)),
            "needs_manual_recovery": bool(
                getattr(lane, "needs_manual_recovery", False)
            ),
            "reload_pending": getattr(lane, "pending_reload_id", None) is not None,
            "last_reload_ack_ok": getattr(lane, "last_reload_ack_ok", None),
            "last_reload_ack_at": getattr(lane, "last_reload_ack_at", None),
            "last_reload_error": getattr(lane, "last_reload_error", None),
            "market_open": (
                _lane_schedule(lane).is_open(now)
                if _lane_schedule(lane) is not None
                else True
            ),
            "ticks": lane.counters.get("ticks", 0),
            "signals": lane.counters.get("signals", 0),
            "trades": lane.counters.get("trades", 0),
            "settlements": lane.counters.get("settlements", 0),
            "unresolved": lane.counters.get("unresolved", 0),
            "stale_ticks": lane.runtime.stale_tick_count,
            "active_trade": bool(getattr(lane.execution, "active_trade", None)),
            "tick_age_seconds": (
                round(
                    now
                    - (
                        getattr(lane.runtime, "last_tick_wall_time", None)
                        or lane.runtime.last_tick_time
                    ),
                    1,
                )
                if (
                    getattr(lane.runtime, "last_tick_wall_time", None)
                    is not None
                    or lane.runtime.last_tick_time is not None
                )
                else None
            ),
            "payout": getattr(lane.runtime.state, "payout_rate", None),
            "observation_grid": _observation_grid(lane.plan),
            "feed": lane.feed.stats,
            "martingale_level": int(
                getattr(
                    getattr(lane.execution, "risk_engine", None),
                    "current_level",
                    getattr(lane.runtime.state, "martingale_level", 1),
                )
                or 1
            ),
            "stake_policy": (
                lane.execution.stake_policy.snapshot()
                if hasattr(lane.execution, "stake_policy")
                else None
            ),
            "rejection": getattr(getattr(lane.runtime, "trigger", None), "last_rejection", None),
            "pipeline": dict(getattr(lane.runtime.state, "pipeline", {}) or {}),
            "event_funnel": dict(
                getattr(lane.runtime.state, "event_funnel", {}) or {}
            ),
            **_readiness_fields(lane.runtime),
        }
        for lane in lanes
    ]
    if lanes:
        payload.update(execution_fields(lanes[0].execution))
    if portfolio is not None:
        payload["portfolio"] = portfolio.status()
    execution_settings = getattr(settings, "execution", None)
    if execution_settings is not None:
        payload["stake"] = float(getattr(execution_settings, "stake", 0.0) or 0.0)
        min_payout = getattr(execution_settings, "min_payout", None)
        if min_payout is not None:
            payload["min_payout"] = int(min_payout)
    payload["collectors"] = [
        _collector_payload(collector, now=time.time())
        for collector in (collectors or [])
    ]
    payload["collection"] = lease.snapshot() if lease is not None else None
    payload["collector_only"] = not bool(lanes)
    guards = []
    for lane in lanes:
        guard_obj = getattr(lane.execution, "guard", None)
        if guard_obj is not None:
            guards.append(guard_obj)
    if guards:
        payload["halted"] = any(bool(getattr(item, "halted", False)) for item in guards)
        payload["halt_reason"] = next(
            (
                getattr(item, "halt_reason", None)
                for item in guards
                if bool(getattr(item, "halted", False))
            ),
            None,
        )
        halted_lane = next(
            (
                lane
                for lane in lanes
                if bool(getattr(getattr(lane.execution, "guard", None), "halted", False))
            ),
            None,
        )
        execution = getattr(halted_lane, "execution", None) if halted_lane is not None else None
        payload["halt_scope"] = (
            getattr(execution, "halt_scope", None) or ("account" if payload["halted"] else None)
        )
        payload["halt_source"] = (
            getattr(execution, "halt_source", None) or ("runner_guard" if payload["halted"] else None)
        )
        payload["halt_run_id"] = getattr(execution, "halt_run_id", None)
        payload["halted_at"] = getattr(execution, "halted_at", None)
    else:
        payload["halted"] = False
        payload["halt_reason"] = None
        payload["halt_scope"] = None
        payload["halt_source"] = None
        payload["halt_run_id"] = None
        payload["halted_at"] = None
    return payload


async def _maybe_request_page_reload(
    client: Any,
    lane: Any,
    *,
    now: float,
    age: float,
    status: StatusReporter,
) -> None:
    """Ask the owning extension tab to reload after a silent page feed."""

    if age < FEED_RELOAD_SECONDS:
        return
    if bool(getattr(lane, "needs_manual_recovery", False)):
        return
    attempts = int(getattr(lane, "reload_attempts", 0))
    symbol = getattr(getattr(lane, "plan", None), "symbol", "?")
    if attempts >= FEED_MAX_RELOADS:
        lane.needs_manual_recovery = True
        status.event(
            "recovery_exhausted",
            asset=symbol,
            attempts=attempts,
            seconds=round(age, 1),
        )
        LOGGER.error(
            "[RECOVERY] %s still has no ticks after %d page reload(s); keep waiting",
            symbol,
            attempts,
        )
        return
    last_reload = getattr(lane, "last_reload_at", None)
    if last_reload is not None and now - float(last_reload) < FEED_RELOAD_COOLDOWN_SECONDS:
        return
    bridge = getattr(client, "bridge", None)
    clients = getattr(bridge, "clients", None)
    if not clients:
        # Extension disconnected: content.js reconnects on its own; do not
        # reload a page while no command channel is available.
        return
    requester = getattr(client, "request_page_reload", None)
    if not callable(requester):
        return
    settings = getattr(getattr(lane, "plan", None), "settings", None)
    asset = getattr(settings, "asset", None)
    active_id = getattr(asset, "active_id", None)
    try:
        sent = await requester(active_id=active_id)
    except Exception:
        LOGGER.exception("page reload request failed for %s", symbol)
        return
    if not sent:
        return
    lane.reload_attempts = attempts + 1
    lane.last_reload_at = now
    lane.reload_requested_at = now
    lane.pending_reload_id = getattr(client, "last_reload_request_id", None)
    lane.last_reload_ack_ok = None
    lane.last_reload_ack_at = None
    lane.last_reload_error = None
    status.event(
        "page_reload_requested",
        asset=symbol,
        attempt=lane.reload_attempts,
        seconds=round(age, 1),
        request_id=lane.pending_reload_id,
    )
    LOGGER.warning(
        "[RECOVERY] %s feed silent %.0fs; requested page reload (attempt %d/%d)",
        symbol,
        age,
        lane.reload_attempts,
        FEED_MAX_RELOADS,
    )


def _check_reload_acks(
    lanes: list,
    client: Any,
    *,
    now: float,
    status: Any,
) -> None:
    """Verify that the extension content script acknowledged a reload request."""

    bridge = getattr(client, "bridge", None) if client is not None else None
    finder = getattr(bridge, "find_ack", None)
    for lane in lanes:
        pending = getattr(lane, "pending_reload_id", None)
        if pending is None:
            continue
        symbol = getattr(getattr(lane, "plan", None), "symbol", "?")
        ack = None
        if callable(finder):
            try:
                ack = finder("reload_tab", request_id=pending)
            except Exception:
                ack = None
        if ack is not None:
            lane.pending_reload_id = None
            lane.last_reload_ack_at = now
            lane.last_reload_ack_ok = bool(ack.get("ok"))
            if lane.last_reload_ack_ok:
                lane.last_reload_error = None
                status.event(
                    "page_reload_ack",
                    asset=symbol,
                    ok=True,
                    request_id=pending,
                )
                LOGGER.info(
                    "[RECOVERY] %s page reload acknowledged by extension",
                    symbol,
                )
            else:
                lane.last_reload_error = (
                    "extension rejected reload request "
                    f"(id={pending})"
                )
                status.event(
                    "page_reload_ack",
                    asset=symbol,
                    ok=False,
                    request_id=pending,
                )
                LOGGER.error(
                    "[RECOVERY] %s page reload rejected by extension (id=%s)",
                    symbol,
                    pending,
                )
            continue
        requested = getattr(lane, "reload_requested_at", None) or getattr(
            lane, "last_reload_at", None
        )
        if requested is not None and now - float(requested) > 5.0:
            lane.pending_reload_id = None
            lane.last_reload_ack_at = now
            lane.last_reload_ack_ok = False
            lane.last_reload_error = (
                "no reload ack from extension; refresh the IQ Option tab "
                "after reloading the extension"
            )
            status.event(
                "page_reload_unacked",
                asset=symbol,
                request_id=pending,
                seconds=round(now - float(requested), 1),
            )
            LOGGER.error(
                "[RECOVERY] %s page reload request (id=%s) was not acknowledged "
                "by the extension; refresh the IQ Option tab after reloading "
                "the extension",
                symbol,
                pending,
            )


async def _heartbeat_loop(
    settings: Settings,
    lanes: list,
    status: StatusReporter,
    *,
    run_id: str,
    portfolio: Optional[Any] = None,
    stop: Optional[StopController] = None,
    client: Optional[Any] = None,
    session_stats: Optional[SessionStats] = None,
    schedules: Optional[Mapping[str, Any]] = None,
    collectors: Optional[list] = None,
    lease: Optional[CollectionLease] = None,
) -> None:
    warned: set[str] = set()
    started = time.time()
    ready_state: dict[str, bool] = {}
    feed_gap_started_at: Optional[float] = None
    first = True
    while True:
        if not first:
            await asyncio.sleep(settings.telemetry.heartbeat_seconds)
        first = False
        now = time.time()
        if lease is not None:
            lease.renew(now=now)
        for owner in [*lanes, *(collectors or [])]:
            flush = getattr(getattr(owner, "tick_store", None), "flush", None)
            if callable(flush):
                try:
                    flush()
                except OSError as exc:
                    LOGGER.warning("[TICKS] flush failed: %s", exc)
        if stop is not None and not stop.event.is_set() and getattr(getattr(settings, "storage", None), "data_root", None) is not None:
            account_name = getattr(settings, "account_name", "") or ""
            pending = pending_stop_reason(settings, account_name)
            if pending:
                stop.request(pending)
        if client is not None and stop is not None:
            take_control = getattr(client, "take_control", None)
            if callable(take_control):
                control = take_control()
                if control in ("stop", "stop_runner", "shutdown"):
                    stop.request("extension_stop")
        for lane in lanes:
            # Broker settlements land in the engine's queue even when the feed
            # is silent; drain them here so counters and cooldown do not wait
            # for a tick that may never come.
            drain = getattr(lane.execution, "pop_settlement", None)
            if callable(drain):
                while True:
                    settlement = drain()
                    if settlement is None:
                        break
                    hook = getattr(lane.runtime, "on_settlement", None)
                    if callable(hook):
                        hook(settlement)
                    stats = session_stats or getattr(lane, "session_stats", None)
                    _record_settlement(
                        settlement,
                        lane.counters,
                        status,
                        session_stats=stats,
                    )
        _check_reload_acks(lanes, client, now=now, status=status)
        open_lane_ages: list[tuple[str, float]] = []
        for lane in lanes:
            schedule = _lane_schedule(lane)
            if schedule is not None and not schedule.is_open(now):
                # A scheduled market break is not a dead feed. Idle the lane
                # without warning or stopping; warm-up restarts after reopen.
                lane.stalled = False
                lane.feed_waiting = False
                lane.reload_attempts = 0
                lane.last_reload_at = None
                lane.needs_manual_recovery = False
                lane.pending_reload_id = None
                lane.reload_requested_at = None
                warned.discard(lane.plan.symbol)
                continue
            last = getattr(
                lane.runtime,
                "last_tick_wall_time",
                getattr(lane.runtime, "last_tick_time", None),
            )
            age = now - (last if last is not None else started)
            if schedule is not None:
                since_open = schedule.seconds_since_open(now)
                if since_open is not None:
                    age = min(age, since_open)
            age = max(0.0, age)
            open_lane_ages.append((lane.plan.symbol, age))
            open_trade = bool(getattr(lane.execution, "active_trade", None))
            if age >= FEED_WARN_SECONDS:
                lane.feed_waiting = True
                lane.stalled = True
                if lane.plan.symbol not in warned:
                    warned.add(lane.plan.symbol)
                    status.event(
                        "feed_stalled",
                        asset=lane.plan.symbol,
                        seconds=round(age, 1),
                        open_trade=open_trade,
                    )
                if not open_trade:
                    await _maybe_request_page_reload(
                        client,
                        lane,
                        now=now,
                        age=age,
                        status=status,
                    )
            else:
                lane.feed_waiting = False
                lane.stalled = False
                warned.discard(lane.plan.symbol)
            symbol = getattr(getattr(lane, "plan", None), "symbol", "?")
            warmup_fn = getattr(lane.runtime, "warmup_status", None)
            if callable(warmup_fn):
                ready = bool(dict(warmup_fn()).get("market_ready", False))
                previous = ready_state.get(symbol)
                if previous is not None and previous != ready:
                    if ready:
                        status.event("market_ready", asset=symbol)
                    else:
                        status.event("warmup_started", asset=symbol)
                ready_state[symbol] = ready
        if open_lane_ages:
            oldest_gap = min(age for _symbol, age in open_lane_ages)
            if feed_gap_started_at is None and oldest_gap >= FEED_GAP_WARN_SECONDS:
                feed_gap_started_at = now - oldest_gap
                status.event(
                    "feed_gap",
                    seconds=round(oldest_gap, 1),
                    lanes=len(open_lane_ages),
                )
            elif feed_gap_started_at is not None and oldest_gap < 5.0:
                status.event(
                    "feed_resumed",
                    gap_seconds=round(max(0.0, now - feed_gap_started_at), 1),
                    lanes=len(open_lane_ages),
                )
                feed_gap_started_at = None
        for lane in lanes:
            refresh = getattr(lane.execution, "refresh_coordinator", None)
            if callable(refresh):
                try:
                    await refresh()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    LOGGER.exception("coordinator refresh failed for %s", lane.plan.symbol)
        payload = _heartbeat_payload(
            settings,
            lanes,
            run_id=run_id,
            status="stopping" if stop is not None and stop.event.is_set() else "running",
            portfolio=portfolio,
            started_at=started,
            collectors=collectors,
            lease=lease,
        )
        status.heartbeat(payload)
        bridge_port = getattr(getattr(settings, "bridge", None), "port", None)
        if bridge_port is not None:
            update_active_runner(
                settings,
                port=int(bridge_port),
                run_id=run_id,
                status=payload["status"],
                collector=bool(lease.is_leader) if lease is not None else False,
            )
        publisher = getattr(client, "publish_system_status", None)
        if (
            client is not None
            and session_stats is not None
            and callable(publisher)
        ):
            schedule_map = dict(schedules or {})
            if not schedule_map:
                for lane in lanes:
                    symbol = getattr(getattr(lane, "plan", None), "symbol", "?")
                    schedule_map[symbol] = _lane_schedule(lane)
            recent = getattr(status, "recent_events", None)
            events = recent() if callable(recent) else []
            try:
                operator = build_operator_status(
                    payload=payload,
                    session_stats=session_stats,
                    lanes=lanes,
                    client=client,
                    schedules=schedule_map,
                    events=events,
                    now=now,
                )
                await publisher(operator)
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("operator status publish failed")


def _record_settlement(
    settlement: Any,
    counters: dict[str, int],
    status: StatusReporter,
    *,
    session_stats: Optional[SessionStats] = None,
) -> None:
    if settlement is None or settlement.trade is None:
        return
    settled = bool(getattr(settlement, "settled", True))
    # Counter semantics: current code counts resolved completions in
    # ``settlements`` and unresolved completions in ``unresolved``; report
    # ``trades_total`` counts all opens including unresolved. Historical run
    # snapshots (e.g. 20261218T030646) may show an unresolved completion in
    # ``settlements`` (24 = 23 settled + 1 unresolved); always trust
    # ``resolved``/``unresolved`` and trade rows for outcome math.
    if settled:
        counters["settlements"] = counters.get("settlements", 0) + 1
        if session_stats is not None:
            session_stats.record_settlement(settlement.trade)
    else:
        counters["unresolved"] = counters.get("unresolved", 0) + 1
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


async def _next_tick_or_stop(
    feed: BridgeFeed,
    stop: StopController,
) -> tuple[Any, bool]:
    """Return ``(tick, False)`` or ``(None, True)`` when shutdown is requested."""

    tick_task = asyncio.create_task(feed.next_tick())
    stop_task = asyncio.create_task(stop.event.wait())
    done, _ = await asyncio.wait(
        {tick_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
    )
    if stop_task in done and stop_task.result():
        tick_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await tick_task
        return None, True
    stop_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await stop_task
    return tick_task.result(), False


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
    stop: Optional[StopController] = None,
    lane: Optional[Any] = None,
    session_stats: Optional[SessionStats] = None,
) -> None:
    if session_stats is None and lane is not None:
        session_stats = getattr(lane, "session_stats", None)
    consecutive_errors = 0
    aggregator = BarAggregator(bar_size) if bar_size else None
    grid_sequence = 0
    asset_settings = getattr(settings, "asset", None) if settings is not None else None
    schedule = getattr(asset_settings, "schedule", None)

    async def handle(tick) -> None:
        nonlocal consecutive_errors
        tick_time = tick.timestamp_ms / 1000.0
        settlement = await execution.on_tick(tick_time, tick.current_price)
        if settlement is not None:
            runtime.on_settlement(settlement)
        _record_settlement(
            settlement,
            counters,
            status,
            session_stats=session_stats,
        )
        if lane is not None and bool(getattr(lane, "feed_waiting", False)):
            reset = getattr(runtime, "reset_market_state", None)
            if callable(reset):
                reset()
            lane.feed_waiting = False
            lane.stalled = False
            lane.reload_attempts = 0
            lane.last_reload_at = None
            lane.needs_manual_recovery = False
            lane.pending_reload_id = None
            lane.reload_requested_at = None
            lane.last_reload_ack_ok = None
            lane.last_reload_ack_at = None
            lane.last_reload_error = None
            status.event(
                "feed_recovered",
                asset=getattr(getattr(lane, "plan", None), "symbol", getattr(runtime, "asset", "")),
            )
            LOGGER.info(
                "[RECOVERY] %s feed recovered; market state reset, warm-up required",
                getattr(getattr(lane, "plan", None), "symbol", ""),
            )
        if schedule is not None and not schedule.entry_allowed(tick_time):
            runtime.state.last_trade_block_reason = (
                "market_closed"
                if not schedule.is_open(tick_time)
                else "pre_close_buffer"
            )
            return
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
            refresh = getattr(execution, "refresh_coordinator", None)
            if callable(refresh):
                await refresh()
            risk_engine = getattr(execution, "risk_engine", None)
            risk_decision = None
            if risk_engine is not None:
                balance = getattr(execution, "balance_amount", None)
                payout = float(
                    getattr(runtime.state, "payout_rate", 0.0)
                    or getattr(getattr(settings, "execution", None), "payout", None)
                    or 0.86
                )
                risk_decision = risk_engine.evaluate(
                    signal,
                    playbook_decision=(signal.context_snapshot or {}).get(
                        "playbook_decision"
                    ),
                    balance=balance,
                    payout=payout,
                    broker_max_stake=max_stake_limit(settings),
                )
                if not risk_decision.allowed:
                    status.event(
                        "order_skipped",
                        reason=risk_decision.reason,
                        risk_decision=risk_decision.to_dict(),
                    )
                    return
                if getattr(settings.execution, "signal_only", False):
                    status.event(
                        "signal_only",
                        asset=getattr(signal, "asset", ""),
                        direction=signal.direction,
                        stake=risk_decision.stake,
                        stake_mode=risk_decision.stake_mode,
                        reason=risk_decision.reason,
                        risk_decision=risk_decision.to_dict(),
                    )
                    await execution.on_signal(
                        signal,
                        tick_time,
                        tick.current_price,
                        risk_decision=risk_decision,
                    )
                    return
                trade = await execution.on_signal(
                    signal, tick_time, tick.current_price, risk_decision=risk_decision
                )
            else:
                trade = await execution.on_signal(
                    signal, tick_time, tick.current_price
                )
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
        if session_stats is not None:
            session_stats.record_trade_open(trade)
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
        if stop is not None:
            raw, stopped = await _next_tick_or_stop(feed, stop)
            if stopped:
                LOGGER.info("[LANE] stop requested; lane exits before a new order")
                return
        else:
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
        for pseudo in bar_close_ticks(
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


def _lane_active_ids(settings: Settings, registry: AssetRegistry) -> set[int]:
    active_ids: set[int] = set()
    for lane in settings.lanes:
        active_id = lane.asset.active_id
        if active_id is None:
            entry = registry.find(lane.asset.symbol)
            active_id = entry.active_id if entry is not None else None
        if active_id is not None:
            try:
                active_ids.add(int(active_id))
            except (TypeError, ValueError):
                pass
    return active_ids


def _build_client(
    settings: Settings,
    registry: AssetRegistry,
    *,
    run_id: Optional[str] = None,
) -> IQClient:
    subscriptions = _lane_active_ids(settings, registry)
    daemon_kwargs = {
        "host": settings.bridge.host,
        "port": settings.bridge.port,
        "assets": registry,
        "daemon": True,
        "run_id": run_id or f"runner-{os.getpid()}",
        "subscriptions": subscriptions,
        "all_frames": not subscriptions,
        "account": settings.account_name,
    }
    if settings.mode == "paper" or getattr(
        settings.execution, "signal_only", False
    ):
        return IQClient(**daemon_kwargs)
    return IQClient(
        journal_path=broker_journal_path(settings),
        limits=OrderLimits(
            max_stake=max_stake_limit(settings),
            max_open_positions=1,
            max_trades_per_session=None,
            kill_switch_path=settings.execution.kill_switch_path,
            demo_only=settings.execution.demo_only,
        ),
        **daemon_kwargs,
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
    portfolio: Optional[Any] = None,
    stake_policy: Optional[Any] = None,
):
    coordinator = getattr(client, "coordinator", None)
    if getattr(settings.execution, "signal_only", False):
        return SignalOnlyExecution(
            settings,
            runtime.state,
            run_id=run_id,
            trade_journal=journals.trades,
            portfolio=portfolio,
            stake_policy=stake_policy,
            coordinator=coordinator,
        )
    if settings.mode == "paper":
        return PaperExecutionEngine(
            settings,
            runtime.state,
            run_id=run_id,
            trade_journal=journals.trades,
            portfolio=portfolio,
            stake_policy=stake_policy,
            coordinator=coordinator,
        )
    floor = int(settings.execution.min_payout)
    calibration_floor = getattr(calibration, "payout_floor", None)
    if calibration_floor is not None:
        floor = max(floor, int(round(float(calibration_floor) * 100)))
    demo = settings.mode != "live"
    balance_id = (
        settings.execution.demo_balance_id
        if demo
        else settings.execution.live_balance_id
    )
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
        demo=demo,
        balance_id=balance_id,
        portfolio=portfolio,
        stake_policy=stake_policy,
    )


def _print_shutdown_summary(
    session: RunSession,
    counters: Mapping[str, int],
    *,
    reason: str,
    failed_lanes: list[str],
) -> None:
    """Print the donor-style shutdown block: paths, metrics, day ledger."""

    paths = dict(session.payload.get("report", {}).get("paths") or {})
    summary: Mapping[str, Any] = {}
    report_path = paths.get("json")
    if report_path:
        try:
            payload = json.loads(Path(report_path).read_text(encoding="utf-8"))
            summary = payload.get("summary") or {}
        except (OSError, json.JSONDecodeError):
            summary = {}
    trades = int(summary.get("trades_total", counters.get("trades", 0)) or 0)
    win_rate = summary.get("win_rate")
    net = summary.get("net", 0.0)
    day = (session.payload.get("execution") or {}).get("live_day")
    if not summary and isinstance(day, Mapping):
        trades = int(day.get("trades", 0) or 0)
        wins = int(day.get("wins", 0) or 0)
        losses = int(day.get("losses", 0) or 0)
        win_rate = wins / (wins + losses) if wins + losses else None
        net = day.get("net_pnl", 0.0)
    runtime = session.payload.get("runtime_seconds")
    print("\nShutdown complete")
    print(f"  Run:     {session.run_id} ({session.settings.mode})")
    print(f"  Reason:  {reason}" + (f" | failed lanes: {', '.join(failed_lanes)}" if failed_lanes else ""))
    print(
        "  Metrics: "
        f"trades={trades} "
        f"win_rate={'n/a' if win_rate is None else f'{float(win_rate) * 100:.1f}%'} "
        f"net={float(net):+.2f} "
        f"runtime={'n/a' if runtime is None else f'{float(runtime) / 60.0:.1f} min'}"
    )
    if paths:
        print(f"  JSON:    {paths.get('json', 'n/a')}")
        print(f"  Markdown:{paths.get('markdown', 'n/a')}")
        print(f"  HTML:    {paths.get('html', 'n/a')}")
    day = (session.payload.get("execution") or {}).get("live_day")
    if isinstance(day, Mapping) and day.get("day"):
        print(
            f"  Day {day['day']}: trades={day.get('trades', 0)} "
            f"wins={day.get('wins', 0)} losses={day.get('losses', 0)} "
            f"net={float(day.get('net_pnl', 0.0)):+.2f}"
        )


async def _run_paper_async(
    settings: Settings,
    *,
    include_ticks: bool,
    duration: float = 0.0,
) -> int:
    settings.validate_for_mode()
    if settings.mode in ("demo", "live"):
        checked: set[Path] = {Path(settings.execution.kill_switch_path)}
        global_kill = getattr(settings, "global_kill_switch_path", None)
        if global_kill is not None:
            checked.add(Path(global_kill))
        for kill_switch in sorted(checked):
            if kill_switch.exists():
                raise SettingsError(
                    f"kill switch present at {kill_switch}; refusing to start "
                    f"account {settings.account_name or settings.mode!r}"
                )
    global_stop, _account_stop = stop_paths(settings, settings.account_name)
    if global_stop.exists():
        raise SettingsError(
            f"global stop marker present at {global_stop}; remove it before starting"
        )
    clear_account_stop(settings, settings.account_name)
    plans = _build_plans(settings)
    collector_lanes = [
        lane for lane in settings.lanes if bool(getattr(lane, "collect_only", False))
    ]
    if not plans and not collector_lanes:
        raise SettingsError("settings define no lanes")
    collector_only = not plans
    shared_stake_policy = _account_stake_policy(settings)
    primary = plans[0] if plans else None
    primary_symbol = primary.symbol if primary is not None else settings.asset.symbol
    if collector_only:
        placeholder = SimpleNamespace(
            package=None,
            engine="collect_only",
            mode="collect_only",
            feature_schema_version="collect_only",
        )
        placeholder_calibration = SimpleNamespace(sources=())
        session = RunSession.open(
            settings,
            lane=placeholder,
            calibration=placeholder_calibration,
            prefix=settings.mode,
            include_ticks=include_ticks,
            with_ledger=False,
            plans=[],
        )
    else:
        session = RunSession.open(
            settings,
            lane=primary.lane,
            calibration=primary.calibration,
            prefix=settings.mode,
            include_ticks=include_ticks,
            plans=plans,
        )
    run_id = session.run_id
    journals = session.journals
    status = session.status
    run_payload = session.payload
    counters: Counter[str] = session.counters
    registry = AssetRegistry.load(default_registry_path(settings.repo_root))
    client = _build_client(settings, registry, run_id=run_id)
    if getattr(client, "daemon_mode", False):
        try:
            ensure_daemon(settings, settings_path=settings.source_path)
        except (SettingsError, RuntimeError, OSError) as exc:
            session.close()
            raise SettingsError(str(exc)) from exc
    # One portfolio for the account: one guard, one ledger, one exposure count.
    portfolio = None if collector_only else Portfolio(
        settings,
        live_ledger=(
            LiveDayLedger(
                settings.execution.live_ledger_root,
                stake=settings.execution.stake,
            )
            if settings.mode == "live"
            else None
        ),
    )
    session_stats = SessionStats(
        run_id=run_id,
        mode=settings.mode,
        started_at=time.time(),
    )
    lanes: list[_Lane] = []
    collectors: list[_Collector] = []
    lease: Optional[CollectionLease] = None
    heartbeat_task: Optional[asyncio.Task] = None
    worker_tasks: list[asyncio.Task] = []
    failed = False
    registered = False
    started_at = time.time()
    stop = StopController()
    stop.install()
    shutdown_reason = "finished"
    if duration and duration > 0:
        loop = asyncio.get_running_loop()
        loop.call_later(
            float(duration),
            stop.request,
            "duration",
        )
        LOGGER.info("bounded run: stopping cleanly after %ss", duration)

    if getattr(settings.execution, "signal_only", False):
        LOGGER.info(
            "[MODE] signal-only - journaling signals/risk for account %s; no "
            "broker order is sent",
            settings.account_name or settings.mode,
        )
    elif settings.mode == "demo":
        LOGGER.warning(
            "[MODE] demo - broker demo orders WILL be sent via ws://%s:%d; "
            "kill switch %s",
            settings.bridge.host,
            settings.bridge.port,
            settings.execution.kill_switch_path,
        )
    elif settings.mode == "live":
        martingale = settings.execution.martingale
        if martingale.enabled:
            ladder = "/".join(f"{value:g}" for value in martingale.amounts)
            LOGGER.warning(
                "[MODE] LIVE - REAL-MONEY orders WILL be sent on balance %s at "
                "%s base stake, martingale ON ladder=%s max_level=%d scope=%s "
                "full_exposure=%g; %d lane(s); no loss cap; kill switch %s",
                settings.execution.live_balance_id,
                settings.execution.stake,
                ladder,
                martingale.max_level,
                getattr(martingale, "scope", "lane"),
                sum(martingale.amounts),
                len(plans),
                settings.execution.kill_switch_path,
            )
        else:
            LOGGER.warning(
                "[MODE] LIVE - REAL-MONEY orders WILL be sent on balance %s at "
                "%s per trade; %d lane(s); no loss cap; kill switch %s",
                settings.execution.live_balance_id,
                settings.execution.stake,
                len(plans),
                settings.execution.kill_switch_path,
            )
    else:
        LOGGER.info(
            "[MODE] paper - local settlement only; no broker order is sent"
        )

    try:
        await client.connect()
        if plans:
            coordinator = getattr(client, "coordinator", None)
            if coordinator is not None:
                try:
                    configure_result = await coordinator.configure(
                        settings_path=str(settings.source_path),
                        settings_hash=settings.settings_hash(),
                        account_settings_hash=settings.account_settings_hash(),
                    )
                except Exception as exc:
                    raise SettingsError(
                        f"coordinator configuration sync failed: {exc}"
                    ) from exc
                if not isinstance(configure_result, Mapping) or not configure_result.get(
                    "ok"
                ):
                    detail = (
                        configure_result.get("error")
                        if isinstance(configure_result, Mapping)
                        else "coordinator unavailable"
                    )
                    raise SettingsError(
                        f"coordinator configuration sync failed: {detail}"
                    )
                try:
                    start_result = await coordinator.start_run(
                        run_id=run_id, reason="startup_reset"
                    )
                except Exception:
                    LOGGER.exception("coordinator start-run reset failed")
                    start_result = None
                if isinstance(start_result, Mapping):
                    if start_result.get("ok"):
                        if start_result.get("cleared"):
                            LOGGER.warning(
                                "[COORDINATOR] cleared stale halt reason=%s "
                                "previous_run=%s previous_scope=%s previous_source=%s",
                                start_result.get("previous_halt_reason"),
                                start_result.get("previous_halted_by_run_id"),
                                start_result.get("previous_halt_scope"),
                                start_result.get("previous_halt_source"),
                            )
                            status.event(
                                "halt_cleared",
                                reason=start_result.get("previous_halt_reason"),
                                source="coordinator",
                                previous_run=start_result.get("previous_halted_by_run_id"),
                                lane_halts=sorted(
                                    (start_result.get("previous_lane_halts") or {}).keys()
                                )
                                or [],
                            )
                        elif start_result.get("refused"):
                            LOGGER.warning(
                                "[COORDINATOR] run-start reset did not clear halt: "
                                "refused=%s reason=%s run=%s",
                                start_result.get("refused"),
                                start_result.get("halt_reason"),
                                run_id,
                            )
                        if start_result.get("halted"):
                            LOGGER.warning(
                                "[COORDINATOR] account still halted at run start: "
                                "reason=%s scope=%s source=%s halted_by_run=%s",
                                start_result.get("halt_reason"),
                                start_result.get("halt_scope"),
                                start_result.get("halt_source"),
                                start_result.get("halted_by_run_id"),
                            )
                    else:
                        LOGGER.warning(
                            "coordinator start_run failed: %s",
                            start_result.get("error"),
                        )
                try:
                    await coordinator.reset_ladder("startup_reset")
                except Exception:
                    LOGGER.exception("startup martingale ladder reset failed")
        register_active_runner(
            settings,
            run_id=run_id,
            account=settings.account_name,
            port=settings.bridge.port,
            pid=os.getpid(),
            mode=settings.mode,
            account_kind=settings.account_kind,
            signal_set=settings.signal_set_name,
            signal_mode=settings.signal.mode,
            stake_mode=settings.execution.stake_mode,
            status="starting",
            started_at=started_at,
            lane_set=settings.lane_set_name,
            lane_set_path=settings.lane_set_path,
            lane_set_sha256=settings.lane_set_sha256,
            lane_selection_source=settings.lane_selection_source,
            excluded_lanes=list(settings.excluded_lanes),
            lanes=[lane.symbol for lane in settings.lanes],
            trading_lanes=[
                lane.symbol
                for lane in settings.lanes
                if not bool(getattr(lane, "collect_only", False))
            ],
            collect_only_lanes=[
                lane.symbol
                for lane in settings.lanes
                if bool(getattr(lane, "collect_only", False))
            ],
            configured_max_open_trades=settings.configured_max_open_trades,
        )
        registered = True
        lease = CollectionLease(
            settings,
            run_id=run_id,
            port=settings.bridge.port,
            account=settings.account_name,
            pid=os.getpid(),
        )
        lease.renew()
        for index, plan in enumerate(plans):
            lane = await _open_lane(
                plan,
                settings=settings,
                client=client,
                registry=registry,
                session=session,
                portfolio=portfolio,
                journals=journals,
                status=status,
                run_id=run_id,
                lease=lease,
                stake_policy=shared_stake_policy,
            )
            lane.session_stats = session_stats
            lanes.append(lane)
            block = run_payload["lanes"][index]
            block["signal"]["observation_grid"] = _observation_grid(plan)
            block["seed"] = {
                "candles": lane.seeded_candles,
                "source": lane.seed_source,
                "asset": lane.history_asset,
            }
        for collector_lane in collector_lanes:
            collectors.append(
                await _open_collector(
                    collector_lane,
                    settings=settings,
                    client=client,
                    registry=registry,
                    lease=lease,
                )
            )
        run_payload["collectors"] = [
            _collector_payload(collector, now=time.time())
            for collector in collectors
        ]
        run_payload["collector_only"] = bool(collector_only)
        if lanes:
            _apply_execution_metadata(run_payload, lanes[0].execution)
        if portfolio is not None:
            run_payload["portfolio"] = portfolio.status()
        session_stats.observe_balance(run_payload.get("execution", {}).get("balance"))
        session.write()
        LOGGER.info(
            "[START] run=%s lanes=%s mode=%s adapter=%s max_open=%s per_asset=%s",
            run_id,
            ",".join(plan.symbol for plan in plans) if plans else ",".join(lane.symbol for lane in collector_lanes),
            settings.mode,
            run_payload["execution"].get("adapter"),
            settings.execution.max_open_trades,
            settings.execution.max_open_trades_per_asset,
        )
        for index, lane in enumerate(lanes):
            LOGGER.info(
                "[LANE] %s engine=%s grid=%s seed=%d signal_set=%s calibration=%s",
                lane.plan.symbol,
                lane.plan.lane.engine,
                _observation_grid(lane.plan),
                lane.seeded_candles,
                lane.plan.settings.signal_set_name,
                _calibration_label(lane.plan.settings),
            )

        heartbeat_task = asyncio.create_task(
            _heartbeat_loop(
                settings,
                lanes,
                status,
                run_id=run_id,
                portfolio=portfolio,
                stop=stop,
                client=client,
                session_stats=session_stats,
                collectors=collectors,
                lease=lease,
            )
        )
        worker_tasks = [
            asyncio.create_task(
                _lane_worker(lane, settings, journals, status, stop=stop)
            )
            for lane in lanes
        ]
        worker_tasks.extend(
            asyncio.create_task(
                _collector_worker(collector, status, stop=stop)
            )
            for collector in collectors
        )
        await asyncio.gather(*worker_tasks)
        shutdown_reason = stop.reason
    except (IQOptionError, SettingsError, ValueError) as exc:
        failed = True
        shutdown_reason = "error"
        LOGGER.error("lane failed: %s", exc)
        status.event("run_error", detail=str(exc))
    finally:
        for task in [heartbeat_task, *worker_tasks]:
            if task is None:
                continue
            if not task.done():
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        for lane in lanes:
            lane.feed.close()
            lane.tick_store.close()
        for collector in collectors:
            collector.feed.close()
            collector.tick_store.close()
        failed_lanes = [lane.plan.symbol for lane in lanes if lane.failed]
        if failed_lanes:
            failed = True
            if shutdown_reason == "finished":
                shutdown_reason = "lane_failed"
        for lane in lanes:
            lane.last_tick_time = lane.runtime.last_tick_time
            try:
                close_settlement = await lane.execution.close(lane.last_tick_time)
            except Exception:
                LOGGER.exception(
                    "execution shutdown failed for %s", lane.plan.symbol
                )
                close_settlement = None
            if close_settlement is not None:
                key = "settlements" if close_settlement.settled else "unresolved"
                lane.counters[key] += 1
                if close_settlement.trade is not None:
                    session_stats.record_settlement(close_settlement.trade)
        coordinator = getattr(client, "coordinator", None) if client is not None else None
        if lanes and coordinator is not None:
            try:
                await coordinator.reset_ladder("graceful_shutdown")
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("graceful martingale ladder reset failed")
        if (lanes or collectors) and client is not None and session_stats is not None:
            try:
                final_payload = _heartbeat_payload(
                    settings,
                    lanes,
                    run_id=run_id,
                    status="stopped",
                    portfolio=portfolio,
                    started_at=started_at,
                    collectors=collectors,
                    lease=lease,
                )
                schedule_map = {
                    getattr(getattr(lane, "plan", None), "symbol", "?"): _lane_schedule(lane)
                    for lane in lanes
                }
                recent = getattr(status, "recent_events", None)
                events = recent() if callable(recent) else []
                operator = build_operator_status(
                    payload=final_payload,
                    session_stats=session_stats,
                    lanes=lanes,
                    client=client,
                    schedules=schedule_map,
                    events=events,
                    now=time.time(),
                )
                await client.publish_system_status(operator)
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.debug("final stopped status publish failed", exc_info=True)
        if lease is not None:
            lease.release()
        await client.close()
        if registered:
            unregister_active_runner(
                settings,
                port=settings.bridge.port,
                run_id=run_id,
            )
            registered = False
        # An account stop marker stays until the next run start so every
        # runner on the account observes the same request.
        archives: dict[str, Any] = {}
        for lane in lanes:
            archives[lane.plan.symbol] = lane.runtime.shutdown(
                lane.last_tick_time
                if lane.last_tick_time is not None
                else time.time()
            )
            lane.tick_store.close()
            for key, value in lane.counters.items():
                counters[key] = counters.get(key, 0) + value
        session.finish(
            failed=failed,
            archive=archives.get(primary_symbol),
            readiness=_readiness_fields(lanes[0].runtime) if lanes else {},
            shutdown_reason=shutdown_reason,
            extra={
                "lanes": _final_lane_blocks(lanes, run_payload, archives),
                "failed_lanes": failed_lanes,
                "collector_only": bool(collector_only),
                "portfolio": portfolio.status() if portfolio is not None else None,
                "collectors": [
                    _collector_payload(collector, now=time.time())
                    for collector in collectors
                ],
                "collection": lease.snapshot() if lease is not None else None,
                "session_stats": session_stats.to_dict(
                    open_trades=portfolio.count() if portfolio is not None else 0,
                    ticks=int(counters.get("ticks", 0) or 0),
                    signals=int(counters.get("signals", 0) or 0),
                ),
            },
            execution=lanes[0].execution if lanes else None,
            broker_journal=broker_journal_path(settings),
        )
        LOGGER.info(
            "[STOP] run=%s reason=%s ticks=%s signals=%s trades=%s "
            "settlements=%s unresolved=%s failed_lanes=%s archives=%s",
            run_id,
            shutdown_reason,
            counters.get("ticks", 0),
            counters.get("signals", 0),
            counters.get("trades", 0),
            counters.get("settlements", 0),
            counters.get("unresolved", 0),
            ",".join(failed_lanes) or "none",
            archives,
        )
        _print_shutdown_summary(
            session,
            counters,
            reason=shutdown_reason,
            failed_lanes=failed_lanes,
        )
        session.close()
        stop.restore()
    return 1 if failed else 0


def _run_check(settings: Settings) -> int:
    settings.validate_for_mode()
    plans = _build_plans(settings)
    adapter = (
        "signal_only"
        if getattr(settings.execution, "signal_only", False)
        else "paper"
        if settings.mode == "paper"
        else "blitz_live"
        if settings.mode == "live"
        else "blitz_demo"
    )
    martingale = settings.execution.martingale
    if martingale.enabled:
        ladder = "/".join(f"{value:g}" for value in martingale.amounts)
        martingale_text = (
            f"on ladder={ladder} max_level={martingale.max_level} "
            f"payout_rate={martingale.payout_rate:g} "
            f"full_exposure={sum(martingale.amounts):g} "
            f"on_bust={martingale.on_bust} halt_scope={martingale.halt_scope} "
            f"max_concurrent={martingale.max_concurrent_trades} scope={martingale.scope}"
        )
    else:
        martingale_text = "off"
    dynamic = settings.execution.dynamic_stake
    if dynamic.enabled:
        dynamic_text = (
            f"on max_multiplier={dynamic.max_multiplier:g} "
            f"max_stake={dynamic.max_stake} "
            f"max_stake_pct_balance={dynamic.max_stake_pct_balance:g}"
        )
        if plans and any(
            getattr(plan.lane.trigger, "playbook_matcher", None) is None
            and not bool(getattr(plan.lane.trigger, "supports_dynamic_stake", False))
            for plan in plans
        ):
            raise SettingsError(
                "execution.dynamic_stake requires playbook.enabled with shadow or "
                "enforce (or a dynamic-stake-capable signal_v6 trigger)"
            )
    else:
        dynamic_text = "off"
    playbook_settings = settings.playbook
    playbook_text = (
        f"{playbook_settings.mode}:{playbook_settings.version}"
        if playbook_settings.enabled
        else "off"
    )
    collector_lanes = [
        lane for lane in settings.lanes if bool(getattr(lane, "collect_only", False))
    ]
    print(
        "check ok: "
        f"run_mode={settings.mode} adapter={adapter} "
        f"lanes={len(plans)} collect_only_lanes={len(collector_lanes)} "
        f"max_open_trades={settings.execution.max_open_trades} "
        f"max_open_trades_per_asset={settings.execution.max_open_trades_per_asset} "
        f"stake={settings.execution.stake:g} "
        f"stake_mode={settings.execution.stake_mode} "
        f"execution_policy={'signal_only' if getattr(settings.execution, 'signal_only', False) else settings.mode} "
        f"max_stake={max_stake_limit(settings):g} "
        f"martingale={martingale_text} "
        f"dynamic_stake={dynamic_text} "
        f"playbook={playbook_text} "
        f"payout={settings.execution.payout} "
        f"min_payout={int(settings.execution.min_payout)} "
        f"kill_switch={settings.execution.kill_switch_path}"
    )
    if settings.excluded_lanes:
        print(
            "excluded lanes: " + ", ".join(settings.excluded_lanes)
        )
    for plan in plans:
        lane = plan.lane
        calibration = plan.calibration
        asset = plan.symbol
        package = lane.package
        if package is None and lane.engine in ("price_v4", "signal_v6"):
            active_families = list(
                getattr(getattr(lane, "trigger", None), "last_family_ids", ()) or ()
            ) or list(getattr(calibration, "enabled_families", ()) or ()) or ["all"]
            package_text = ""
            if lane.engine == "signal_v6":
                package_text = (
                    f" mode={getattr(calibration, 'mode', None)}"
                    f" package={getattr(calibration, 'trained_package_id', None) or 'none'}"
                    f" package_scope={getattr(calibration, 'trained_package_promotion_scope', None) or 'n/a'}"
                    f" package_evidence={getattr(calibration, 'trained_package_evidence_status', None) or 'n/a'} "
                )
            details = (
                f"bundle={getattr(calibration, 'bundle_id', None)} "
                f"evidence={getattr(calibration, 'evidence_status', None)} "
                f"production_ready={getattr(calibration, 'production_ready', None)} "
                f"allow_watch={getattr(calibration, 'allow_watch_families', None)} "
                f"{package_text}"
                f"live_pilot={getattr(calibration, 'live_pilot', False)} "
                f"families={active_families} "
                "grid=5s_in_trigger"
            )
        else:
            details = (
                f"package={package.version}/{package.promotion_scope} "
                f"generation={getattr(package, 'model_generation', '') or 'v4'} "
                f"schema={getattr(package, 'artifact_schema_version', None)} "
                f"feature_schema={getattr(package, 'feature_schema_version', '') or 'n/a'} "
                f"grid={getattr(package, 'observation_grid', 'tick')}"
                if package is not None
                else "package=none (rule/manual mode) grid=tick"
            )
        floor = getattr(calibration, "payout_floor", None)
        floor_text = f" floor={float(floor):.4f}" if floor is not None else ""
        tier = getattr(calibration, "trained_tier", None)
        trained_profile_id = getattr(calibration, "trained_profile_id", None)
        trained_admission = getattr(calibration, "trained_admission", None)
        tier_text = ""
        if tier or trained_profile_id or trained_admission:
            admission = (
                trained_admission
                if isinstance(trained_admission, dict)
                else dict(trained_admission or {})
            )
            floor_value = admission.get("min_probability")
            ev_value = admission.get("min_expected_value")
            tier_text = (
                f" tier={tier or 'n/a'}"
                f" tier_profile={trained_profile_id or 'n/a'}"
                f" admission_floor="
                f"{'n/a' if floor_value is None else format(float(floor_value), 'g')}"
                f" admission_min_ev="
                f"{'n/a' if ev_value is None else format(float(ev_value), 'g')}"
                f" cooldown={float(getattr(calibration, 'signal_cooldown_seconds', 60.0)):g}s"
            )
        effective_min = int(settings.execution.min_payout)
        if floor is not None:
            effective_min = max(effective_min, int(round(float(floor) * 100)))
        schedule = getattr(plan.settings.asset, "schedule", None)
        schedule_text = " schedule=none"
        if schedule is not None:
            now = time.time()
            schedule_text = (
                f" schedule={schedule.describe()}"
                f" market={'open' if schedule.is_open(now) else 'closed'}"
                f" entry={'allowed' if schedule.entry_allowed(now) else 'blocked'}"
                f" buffer={schedule.entry_buffer_seconds:g}s"
            )
        print(
            f"  lane {asset}: active_id={plan.settings.asset.active_id} "
            f"engine={lane.engine} engine_mode={lane.mode} "
            f"min_tick={tick_size(calibration, asset)}"
            f"{floor_text} min_payout={effective_min} "
            f"payout={plan.settings.execution.payout} "
            f"stake={plan.settings.execution.stake:g} "
            f"calibration={_calibration_label(plan.settings)} "
            f"signal_set={plan.settings.signal_set_name} "
            f"{details}{tier_text}{schedule_text}"
        )
    for lane in collector_lanes:
        schedule = getattr(lane.asset, "schedule", None)
        schedule_text = " schedule=none"
        if schedule is not None:
            now = time.time()
            schedule_text = (
                f" schedule={schedule.describe()}"
                f" market={'open' if schedule.is_open(now) else 'closed'}"
                f" buffer={schedule.entry_buffer_seconds:g}s"
            )
        print(
            f"  lane {lane.symbol}: active_id={lane.asset.active_id} "
            "mode=collect_only (live tick collection, no orders)"
            f"{schedule_text}"
        )
    if settings.mode == "demo":
        balance_note = (
            f" {settings.execution.demo_balance_id}"
            if settings.execution.demo_balance_id is not None
            else ""
        )
        stake_note = (
            f"martingale max_level={martingale.max_level} "
            f"full_exposure={sum(martingale.amounts):g}"
            if martingale.enabled
            else "fixed stake"
        )
        print(
            "warning: mode=demo places Blitz orders on the demo account"
            f"{balance_note} via ws://{settings.bridge.host}:{settings.bridge.port}; "
            f"one position per asset, {stake_note}, demo balance only"
        )
    elif settings.mode == "live":
        extra = (
            f"; martingale {martingale_text} "
            "(warn if balance < full exposure; orders refused if balance < current rung)"
            if martingale.enabled
            else ""
        )
        print(
            "warning: mode=live sends REAL-MONEY orders on balance "
            f"{settings.execution.live_balance_id}; no loss cap{extra}"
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
            daemon=True,
            run_id=f"discover-{os.getpid()}",
            all_frames=True,
            account=settings.account_name,
        )
        if getattr(client, "daemon_mode", False):
            ensure_daemon(settings, settings_path=settings.source_path)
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
    except (IQOptionError, SettingsError, RuntimeError, OSError) as exc:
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
        decision_root=data_root / "decisions",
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
        candidate_ledger=session.ledger_for(settings.asset.symbol),
        decision_journal=session.decision_journal_for(settings.asset.symbol),
        run_id=run_id,
    )
    paper = (
        SignalOnlyExecution(
            settings,
            runtime.state,
            run_id=run_id,
            trade_journal=journals.trades,
        )
        if getattr(settings.execution, "signal_only", False)
        else PaperExecutionEngine(
            settings,
            runtime.state,
            run_id=run_id,
            trade_journal=journals.trades,
        )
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
                runtime.on_settlement(settlement)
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


SETTINGS_FILE = "settings.json"
TEST_SETTINGS_FILE = "settings.test.json"


def _load(
    repo_root: Path,
    account: str,
    *,
    test: bool = False,
    paper: bool = False,
    signal_only: bool = False,
    lane_set: Optional[str] = None,
    lane_names: Optional[list[str]] = None,
    exclude_lanes: Optional[list[str]] = None,
) -> Settings:
    path = TEST_SETTINGS_FILE if test else SETTINGS_FILE
    return load_settings(
        path,
        account=account,
        repo_root=repo_root,
        paper=paper,
        signal_only=signal_only,
        lane_set=lane_set,
        lane_names=lane_names,
        exclude_lanes=exclude_lanes,
        enforce_lane_selection=True,
    )


def _add_lane_selection_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--lane-set",
        dest="lane_set",
        action="append",
        default=None,
        help="static lane-set name/path under config/lane_sets or explicit JSON path (once)",
    )
    parser.add_argument(
        "--lanes",
        action="append",
        default=None,
        help="comma-separated lane symbols (max 10; repeatable)",
    )
    parser.add_argument(
        "--lane",
        dest="lane",
        action="append",
        default=None,
        help="lane symbol to include (repeatable; max 10 total)",
    )
    parser.add_argument(
        "--exclude",
        dest="exclude",
        action="append",
        default=None,
        help="lane symbol to remove from --lane-set (repeatable; comma-separated; requires --lane-set)",
    )


def _lane_selection_args(
    args: argparse.Namespace,
) -> tuple[Optional[str], Optional[list[str]], Optional[list[str]]]:
    raw_sets = getattr(args, "lane_set", None)
    if isinstance(raw_sets, (list, tuple)):
        if len(raw_sets) > 1:
            raise SettingsError("--lane-set may be given only once per run")
        lane_set = raw_sets[0] if raw_sets else None
    else:
        lane_set = raw_sets
    inline_provided = bool(
        getattr(args, "lanes", None) or getattr(args, "lane", None)
    )
    chunks: list[str] = []
    for raw in getattr(args, "lanes", None) or []:
        parts = [part.strip() for part in str(raw).split(",")]
        if any(not part for part in parts):
            raise SettingsError("--lanes contains an empty lane symbol")
        chunks.extend(parts)
    for raw in getattr(args, "lane", None) or []:
        parts = [part.strip() for part in str(raw).split(",")]
        if any(not part for part in parts):
            raise SettingsError("--lane contains an empty lane symbol")
        chunks.extend(parts)
    names = chunks if inline_provided else None
    if names is not None and not names:
        raise SettingsError("--lanes/--lane must select at least one lane")
    raw_excludes = getattr(args, "exclude", None)
    excluded: Optional[list[str]] = None
    if raw_excludes is not None:
        excluded = []
        for raw in raw_excludes:
            parts = [part.strip() for part in str(raw).split(",")]
            if any(not part for part in parts):
                raise SettingsError("--exclude contains an empty lane symbol")
            excluded.extend(parts)
        if not excluded:
            raise SettingsError("--exclude must name at least one lane")
        if len(set(excluded)) != len(excluded):
            raise SettingsError("--exclude contains duplicate symbols")
        if lane_set is None:
            raise SettingsError("--exclude may be used only with --lane-set")
    return lane_set, names, excluded


def _run_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="runner.py",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("account", help="account name declared in settings.json")
    parser.add_argument(
        "--test",
        action="store_true",
        help=f"use the local untracked {TEST_SETTINGS_FILE} sandbox",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--paper",
        action="store_true",
        help="settle locally (paper) using the account's lanes and risk",
    )
    mode.add_argument(
        "--signal-only",
        dest="signal_only",
        action="store_true",
        help="emit and journal signals/risk without placing paper/broker orders",
    )
    parser.add_argument("--no-tick-journal", action="store_true")
    parser.add_argument(
        "--seconds",
        type=float,
        default=0.0,
        help="stop cleanly after N seconds; 0 runs until interrupted",
    )
    _add_lane_selection_args(parser)
    return parser


def _check_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="runner.py check",
        description="Validate settings, calibration, executor, and the selected engine.",
    )
    parser.add_argument("account", help="account name declared in settings.json")
    parser.add_argument(
        "--test",
        action="store_true",
        help=f"use the local untracked {TEST_SETTINGS_FILE} sandbox",
    )
    _add_lane_selection_args(parser)
    return parser


def _discover_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="runner.py asset-discover",
        description="List observed active_ids on the account's bridge port.",
    )
    parser.add_argument("account", help="account name declared in settings.json")
    parser.add_argument("--test", action="store_true")
    parser.add_argument("--seconds", type=float, default=30.0)
    return parser


def _replay_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="runner.py replay",
        description="Replay a JSONL tick fixture through the account's paper runtime.",
    )
    parser.add_argument("account", help="account name declared in settings.json")
    parser.add_argument("--input", required=True)
    parser.add_argument("--data-root", required=True)
    parser.add_argument(
        "--signal-only",
        action="store_true",
        help="journal signals/risk without paper settlement during replay",
    )
    parser.add_argument("--test", action="store_true")
    _add_lane_selection_args(parser)
    return parser


def main(argv: Optional[Iterable[str]] = None) -> int:
    args_list = list(argv) if argv is not None else list(sys.argv[1:])

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    warnings.filterwarnings("ignore", message=".*Trying to unpickle estimator.*")

    run_parser = _run_parser()
    if not args_list:
        try:
            accounts = available_accounts(SETTINGS_FILE, repo_root=ROOT)
        except SettingsError as exc:
            LOGGER.error("settings error: %s", exc)
            return 2
        run_parser.print_usage(sys.stderr)
        print(
            "accounts: " + (", ".join(accounts) if accounts else "(none declared)"),
            file=sys.stderr,
        )
        return 2
    first = args_list[0]
    if first in ("-h", "--help"):
        run_parser.print_help()
        return 0
    command: Optional[str] = None
    if first in ("check", "asset-discover", "replay"):
        command = first
        sub_args = args_list[1:]
        if first == "check":
            if not sub_args:
                _check_parser().print_usage(sys.stderr)
                return 2
            if sub_args[0] in ("-h", "--help"):
                _check_parser().print_help()
                return 0
            args = _check_parser().parse_args(sub_args)
        elif first == "asset-discover":
            if not sub_args:
                _discover_parser().print_usage(sys.stderr)
                return 2
            if sub_args[0] in ("-h", "--help"):
                _discover_parser().print_help()
                return 0
            args = _discover_parser().parse_args(sub_args)
        else:
            if not sub_args:
                _replay_parser().print_usage(sys.stderr)
                return 2
            if sub_args[0] in ("-h", "--help"):
                _replay_parser().print_help()
                return 0
            args = _replay_parser().parse_args(sub_args)
    else:
        args = run_parser.parse_args(args_list)

    try:
        lane_set_arg, lane_names_arg, exclude_lanes_arg = _lane_selection_args(args)
        settings = _load(
            ROOT,
            args.account,
            test=bool(getattr(args, "test", False)),
            paper=bool(getattr(args, "paper", False)),
            signal_only=bool(getattr(args, "signal_only", False))
            if command in (None, "replay")
            else False,
            lane_set=lane_set_arg,
            lane_names=lane_names_arg,
            exclude_lanes=exclude_lanes_arg,
        )
    except SettingsError as exc:
        LOGGER.error("settings error: %s", exc)
        print(f"runner.py: {exc}", file=sys.stderr)
        return 2

    if command is None:
        try:
            return asyncio.run(
                _run_paper_async(
                    settings,
                    include_ticks=not args.no_tick_journal,
                    duration=args.seconds,
                )
            )
        except KeyboardInterrupt:
            LOGGER.warning(
                "%s runner forced to stop.", str(settings.mode).upper()
            )
            return 1
        except IQOptionError as exc:
            LOGGER.error("lane cannot start: %s", exc)
            return 1
        except (SettingsError, ValueError) as exc:
            LOGGER.error("run error: %s", exc)
            return 2
    if command == "check":
        try:
            return _run_check(settings)
        except (SettingsError, ValueError) as exc:
            LOGGER.error("check failed: %s", exc)
            return 2
    if command == "asset-discover":
        try:
            return _discover_asset(settings, args.seconds)
        except SettingsError as exc:
            LOGGER.error("asset discovery error: %s", exc)
            return 2
    if command == "replay":
        try:
            settings = replace(settings, mode="paper")
            return _run_replay(
                settings,
                input_path=Path(args.input),
                data_root=Path(args.data_root),
            )
        except (SettingsError, ValueError, OSError) as exc:
            LOGGER.error("replay error: %s", exc)
            return 2
    run_parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
