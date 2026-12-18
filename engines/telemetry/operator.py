"""Operator-facing status model: session stats, warm-up progress, feed health.

The heartbeat payload remains the machine artifact (``status.json``); this
module folds the same facts into one compact, human-readable document pushed
to the Chrome extension popup. It never owns trading state and never changes
signals or execution.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional


def _number(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _finite_round(value: Any, digits: int = 2) -> Optional[float]:
    number = _number(value)
    if number is None:
        return None
    return round(number, digits)


def _outcome_label(outcome: Any) -> str:
    label = str(outcome or "").strip().lower()
    if label == "win":
        return "win"
    if label in ("loss", "loose", "lose", "lost"):
        return "loss"
    if label in ("draw", "equal", "tie"):
        return "draw"
    return "unknown"


@dataclass
class SessionStats:
    """Running statistics for one runner process.

    Reset only when a new process starts; feed recovery and page reloads leave
    it untouched. The persistent UTC-day ledger is reported separately.
    """

    run_id: str
    mode: str
    started_at: float
    starting_balance: Optional[float] = None
    current_balance: Optional[float] = None
    balance_low: Optional[float] = None
    balance_high: Optional[float] = None
    trades_opened: int = 0
    settled: int = 0
    wins: int = 0
    losses: int = 0
    draws: int = 0
    unknown: int = 0
    net_pnl: float = 0.0
    staked: float = 0.0
    losing_streak: int = 0
    max_losing_streak: int = 0
    last_trade: Optional[Dict[str, Any]] = None
    last_settlement_at: Optional[float] = None

    def observe_balance(self, balance: Any) -> None:
        value = _number(balance)
        if value is None:
            return
        if self.starting_balance is None:
            self.starting_balance = value
            self.balance_low = value
            self.balance_high = value
        self.current_balance = value
        if self.balance_low is None or value < self.balance_low:
            self.balance_low = value
        if self.balance_high is None or value > self.balance_high:
            self.balance_high = value

    def record_trade_open(self, trade: Any, *, now: Optional[float] = None) -> None:
        if trade is None:
            return
        self.trades_opened += 1
        stake = _number(_field(trade, "stake"))
        if stake is not None:
            self.staked += stake
        self.last_trade = {
            "trade_id": _field(trade, "trade_id"),
            "direction": _field(trade, "direction"),
            "stake": _finite_round(stake, 2),
            "payout": _field(trade, "payout"),
            "entry_price": _finite_round(_field(trade, "entry_price"), 4),
            "expiry_time": _finite_round(_field(trade, "expiry_time"), 3),
            "option_id": _field(trade, "broker_option_id"),
            "mode": _field(trade, "mode"),
            "outcome": "open",
            "at": round(now if now is not None else time.time(), 3),
        }

    def record_settlement(
        self, trade: Any, *, now: Optional[float] = None
    ) -> None:
        if trade is None:
            return
        outcome = _outcome_label(_field(trade, "outcome"))
        profit = _number(_field(trade, "profit")) or 0.0
        self.settled += 1
        if outcome == "win":
            self.wins += 1
            self.losing_streak = 0
        elif outcome == "loss":
            self.losses += 1
            self.losing_streak += 1
            self.max_losing_streak = max(
                self.max_losing_streak, self.losing_streak
            )
        elif outcome == "draw":
            self.draws += 1
            self.losing_streak = 0
        else:
            self.unknown += 1
            self.losing_streak = 0
        self.net_pnl += profit
        stamp = now if now is not None else time.time()
        self.last_settlement_at = stamp
        self.last_trade = {
            "trade_id": _field(trade, "trade_id"),
            "direction": _field(trade, "direction"),
            "stake": _finite_round(_field(trade, "stake"), 2),
            "payout": _field(trade, "payout"),
            "entry_price": _finite_round(_field(trade, "entry_price"), 4),
            "expiry_time": _finite_round(_field(trade, "expiry_time"), 3),
            "option_id": _field(trade, "broker_option_id"),
            "mode": _field(trade, "mode"),
            "outcome": outcome,
            "profit": round(profit, 2),
            "status": _field(trade, "status"),
            "at": round(stamp, 3),
        }

    def to_dict(
        self,
        *,
        open_trades: int = 0,
        ticks: int = 0,
        signals: int = 0,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        moment = time.time() if now is None else float(now)
        decided = self.wins + self.losses
        balance_change = None
        if self.starting_balance is not None and self.current_balance is not None:
            balance_change = round(
                self.current_balance - self.starting_balance, 2
            )
        return {
            "run_id": self.run_id,
            "mode": self.mode,
            "started_at": self.started_at,
            "runtime_seconds": round(max(0.0, moment - self.started_at), 1),
            "starting_balance": _finite_round(self.starting_balance, 2),
            "current_balance": _finite_round(self.current_balance, 2),
            "balance_change": balance_change,
            "balance_low": _finite_round(self.balance_low, 2),
            "balance_high": _finite_round(self.balance_high, 2),
            "ticks": int(ticks),
            "signals": int(signals),
            "trades_opened": int(self.trades_opened),
            "open_trades": int(open_trades),
            "settled": int(self.settled),
            "wins": int(self.wins),
            "losses": int(self.losses),
            "draws": int(self.draws),
            "unknown": int(self.unknown),
            "win_rate": round(self.wins / decided, 4) if decided else None,
            "net_pnl": round(self.net_pnl, 2),
            "staked": round(self.staked, 2),
            "losing_streak": int(self.losing_streak),
            "max_losing_streak": int(self.max_losing_streak),
            "last_trade": dict(self.last_trade) if self.last_trade else None,
            "last_settlement_at": self.last_settlement_at,
        }


def _field(item: Any, name: str) -> Any:
    if isinstance(item, Mapping):
        return item.get(name)
    return getattr(item, name, None)


def _trade_dict(trade: Any) -> Optional[Dict[str, Any]]:
    if trade is None:
        return None
    return {
        "trade_id": _field(trade, "trade_id"),
        "mode": _field(trade, "mode"),
        "direction": _field(trade, "direction"),
        "entry_price": _finite_round(_field(trade, "entry_price"), 4),
        "stake": _finite_round(_field(trade, "stake"), 2),
        "payout": _field(trade, "payout"),
        "expiry_time": _finite_round(_field(trade, "expiry_time"), 3),
        "option_id": _field(trade, "broker_option_id"),
        "status": _field(trade, "status"),
    }


def _schedule_block(schedule: Any, now: float) -> Dict[str, Any]:
    if schedule is None:
        return {"configured": False, "open": True, "entry_allowed": True}
    try:
        is_open = bool(schedule.is_open(now))
    except Exception:
        is_open = True
    try:
        entry_allowed = bool(schedule.entry_allowed(now))
    except Exception:
        entry_allowed = is_open
    payload: Dict[str, Any] = {
        "configured": True,
        "open": is_open,
        "entry_allowed": entry_allowed,
    }
    for attr in (
        "timezone_offset_hours",
        "entry_buffer_seconds",
        "next_open_at",
        "seconds_to_close",
    ):
        value = getattr(schedule, attr, None)
        if callable(value):
            try:
                value = value(now) if attr == "seconds_to_close" else value()
            except Exception:
                value = None
        if value is not None:
            payload[attr] = value
    return payload


def lane_operator_status(
    lane: Any,
    *,
    now: float,
    schedule: Any = None,
) -> Dict[str, Any]:
    """One lane's feed/readiness view for the popup."""

    plan = getattr(lane, "plan", None)
    symbol = getattr(plan, "symbol", None) or getattr(plan, "asset", None) or "?"
    runtime = getattr(lane, "runtime", None)
    warmup_fn = getattr(runtime, "warmup_status", None)
    if callable(warmup_fn):
        try:
            warmup = dict(warmup_fn(now=now))
        except Exception:
            warmup = {}
    else:
        warmup = {}
        readiness = getattr(runtime, "readiness", None) or {}
        if isinstance(readiness, Mapping):
            warmup.update(
                {
                    "snapshot_ready": readiness.get("snapshot_ready"),
                    "market_ready": readiness.get("market_ready"),
                    "tick_profiles_ready": readiness.get("tick_profiles_ready"),
                    "warmup_reason": readiness.get("warmup_reason"),
                }
            )
    feed = getattr(lane, "feed", None)
    feed_stats: Dict[str, Any] = {}
    stats = getattr(feed, "stats", None)
    if isinstance(stats, Mapping):
        feed_stats.update(stats)
    active_ids: Dict[str, int] = {}
    diag_fn = getattr(feed, "diagnostics", None)
    if callable(diag_fn):
        try:
            diag = dict(diag_fn())
        except Exception:
            diag = {}
        diag_stats = diag.get("stats")
        if isinstance(diag_stats, Mapping):
            feed_stats.update(diag_stats)
        diag_ids = diag.get("active_ids")
        if isinstance(diag_ids, Mapping):
            active_ids = {str(key): int(value) for key, value in diag_ids.items()}
    execution = getattr(lane, "execution", None)
    active_trade = _trade_dict(getattr(execution, "active_trade", None))
    counters = getattr(lane, "counters", {}) or {}
    feed_waiting = bool(getattr(lane, "feed_waiting", False))
    needs_manual = bool(getattr(lane, "needs_manual_recovery", False))
    feed_state = (
        "needs_manual_recovery"
        if needs_manual
        else "waiting_for_feed"
        if feed_waiting
        else "running"
    )
    last_tick_wall = getattr(runtime, "last_tick_wall_time", None)
    last_tick = getattr(runtime, "last_tick_time", None)
    tick_age = None
    if last_tick_wall is not None or last_tick is not None:
        tick_age = round(now - float(last_tick_wall or last_tick), 1)
    rejection = getattr(
        getattr(runtime, "trigger", None), "last_rejection", None
    )
    state = getattr(runtime, "state", None)
    return {
        "symbol": symbol,
        "feed_state": feed_state,
        "stalled": bool(getattr(lane, "stalled", False)),
        "market_open": (
            _schedule_block(schedule, now).get("open", True)
            if schedule is not None
            else True
        ),
        "failed": bool(getattr(lane, "failed", False)),
        "ticks": int(counters.get("ticks", 0) or 0),
        "signals": int(counters.get("signals", 0) or 0),
        "trades": int(counters.get("trades", 0) or 0),
        "settlements": int(counters.get("settlements", 0) or 0),
        "tick_age_seconds": tick_age,
        "reload_attempts": int(getattr(lane, "reload_attempts", 0) or 0),
        "needs_manual_recovery": needs_manual,
        "reload_pending": getattr(lane, "pending_reload_id", None) is not None,
        "last_reload_at": getattr(lane, "last_reload_at", None),
        "last_reload_ack_ok": getattr(lane, "last_reload_ack_ok", None),
        "last_reload_ack_at": getattr(lane, "last_reload_ack_at", None),
        "last_reload_error": getattr(lane, "last_reload_error", None),
        "warmup": warmup,
        "rejection": dict(rejection) if isinstance(rejection, Mapping) else rejection,
        "event_funnel": dict(getattr(state, "event_funnel", {}) or {}),
        "pipeline": dict(getattr(state, "pipeline", {}) or {}),
        "feed": feed_stats,
        "active_ids": active_ids,
        "active_trade": active_trade,
        "block_reason": getattr(state, "last_trade_block_reason", None),
    }


def extension_diagnostics(client: Any, *, now: float) -> Dict[str, Any]:
    bridge = getattr(client, "bridge", None)
    clients = getattr(bridge, "clients", None)
    clients_count = len(clients) if clients is not None else 0
    last_frames = getattr(bridge, "client_last_frame", None) or {}
    capture_age = None
    if isinstance(last_frames, Mapping) and last_frames:
        newest = max(float(value) for value in last_frames.values())
        capture_age = round(max(0.0, now - newest), 1)
    statuses: List[Dict[str, Any]] = []
    raw_statuses = getattr(bridge, "client_status", None) or {}
    if isinstance(raw_statuses, Mapping):
        for client_id, info in raw_statuses.items():
            if not isinstance(info, Mapping):
                continue
            received = info.get("received_at")
            statuses.append(
                {
                    "client_id": client_id,
                    "socket": info.get("socket"),
                    "last_message_age_ms": info.get("last_message_age_ms"),
                    "visibility": info.get("visibility"),
                    "age_seconds": (
                        round(max(0.0, now - float(received)), 1)
                        if received is not None
                        else None
                    ),
                }
            )
    return {
        "bridge_connected": clients_count > 0,
        "clients": clients_count,
        "last_capture_age_seconds": capture_age,
        "frames_total": int(
            getattr(getattr(bridge, "frames", None), "__len__", lambda: 0)()
        ),
        "page_clients": statuses,
    }


def _progress_detail(warmup: Mapping[str, Any]) -> str:
    completed = warmup.get("completed_candles")
    required = warmup.get("required_candles", 8)
    covered = warmup.get("covered_candles")
    required_covered = warmup.get("required_covered_candles", 7)
    parts = [
        f"Warm-up {completed if completed is not None else 0}/{required} candles",
        f"{covered if covered is not None else 0}/{required_covered} tick-covered",
    ]
    eta = _number(warmup.get("eta_seconds"))
    if eta is not None and eta > 0:
        if eta >= 60:
            parts.append(f"ETA {int(eta // 60)}m {int(eta % 60):02d}s")
        else:
            parts.append(f"ETA {int(round(eta))}s")
    reason = warmup.get("warmup_reason")
    if reason and reason != "candles_warming":
        parts.append(str(reason).replace("_", " "))
    return " • ".join(parts)


_HALT_REASON_HINTS = {
    "settlement_timeout": "broker settlement could not be confirmed",
    "settlement_error": "broker settlement failed",
    "order_unconfirmed": "order confirmation was lost",
    "order_timeout": "order confirmation timed out",
    "kill_switch": "kill switch active",
}


def _halt_summary(
    payload: Mapping[str, Any],
    guard: Any = None,
) -> Dict[str, Any]:
    """Resolve one structured halt description for operator status."""

    guard_map = guard if isinstance(guard, Mapping) else {}
    payload_halted = bool(payload.get("halted"))
    guard_halted = bool(guard_map.get("halted"))
    active = bool(payload_halted or guard_halted)
    reason_raw = guard_map.get("halt_reason") or payload.get("halt_reason")
    reason = str(reason_raw) if reason_raw not in (None, "") else ("halted" if active else None)
    scope = (
        payload.get("halt_scope")
        or guard_map.get("halt_scope")
        or ("account" if active else None)
    )
    source = (
        payload.get("halt_source")
        or guard_map.get("halt_source")
        or "runner_guard"
    )
    halt_run_id = payload.get("halt_run_id") or guard_map.get("halted_by_run_id")
    halted_at = payload.get("halted_at")
    if halted_at is None:
        halted_at = guard_map.get("halted_at")
    current_run = payload.get("run_id")
    stale = bool(
        active
        and halt_run_id
        and current_run
        and str(halt_run_id) != str(current_run)
    )
    accepted_source = str(source or "runner_guard")
    detail = ""
    if active:
        reason_text = str(reason or "unknown reason")
        if stale:
            detail = (
                f"Account trading halted by previous run {halt_run_id}: "
                f"{reason_text}. No new orders will be placed. Confirm the "
                "account is flat, then restart the runner and bridge daemon."
            )
        elif reason_text == "kill_switch":
            detail = (
                "Trading halted: kill switch is active. "
                "Remove the kill switch file to resume."
            )
        elif str(scope) == "lane":
            detail = f"Lane trading halted: {reason_text}."
        else:
            hint = _HALT_REASON_HINTS.get(reason_text)
            hint_text = f" ({hint})" if hint else ""
            if accepted_source in ("runner_guard", "guard"):
                source_label = "guard"
            elif accepted_source in ("coordinator", "coordinator_halt"):
                source_label = "coordinator"
            else:
                source_label = accepted_source
            detail = (
                f"Account trading halted by {source_label}: {reason_text}"
                f"{hint_text}. No new orders will be placed."
            )
        reason = reason_text
    return {
        "active": active,
        "scope": scope if active else None,
        "reason": reason if active else None,
        "source": accepted_source if active else None,
        "run_id": halt_run_id if active else None,
        "halted_at": halted_at if active else None,
        "stale_previous_run": stale if active else False,
        "detail": detail,
    }


def _overall_state(
    *,
    payload: Mapping[str, Any],
    lanes: List[Mapping[str, Any]],
    warmup: Mapping[str, Any],
    open_trade: Optional[Mapping[str, Any]],
    schedule: Mapping[str, Any],
    now: float,
) -> tuple[str, str, str]:
    runner_status = str(payload.get("status") or "running")
    mode = str(payload.get("mode") or "paper").upper()
    portfolio = payload.get("portfolio") or {}
    guard = portfolio.get("guard") if isinstance(portfolio, Mapping) else {}
    halt = _halt_summary(payload, guard)
    if runner_status != "running":
        return (
            "stopped",
            f"RUNNER {runner_status.upper()}",
            "The runner process is not running.",
        )
    manual = [lane for lane in lanes if lane.get("needs_manual_recovery")]
    if manual:
        names = ", ".join(str(lane.get("symbol")) for lane in manual)
        return (
            "needs_manual_recovery",
            "MANUAL RECOVERY NEEDED",
            f"{names}: feed silent and automatic page reloads did not recover it.",
        )
    if halt["active"]:
        return (
            "halted",
            "TRADING HALTED",
            str(halt["detail"]),
        )
    if lanes and all(not bool(lane.get("market_open", True)) for lane in lanes):
        return (
            "market_closed",
            "MARKET CLOSED",
            "Scheduled market closure — waiting for the next open.",
        )
    waiting = [lane for lane in lanes if lane.get("feed_state") == "waiting_for_feed"]
    if waiting:
        names = ", ".join(str(lane.get("symbol")) for lane in waiting)
        return (
            "waiting_for_feed",
            "WAITING FOR FEED",
            f"{names}: no ticks from the chart yet; recovery watchdog is active.",
        )
    if lanes and any(not bool(lane.get("market_open", True)) for lane in lanes):
        return (
            "market_closed",
            "MARKET CLOSED",
            "The primary lane's market is scheduled closed.",
        )
    market_ready = bool(warmup.get("market_ready", False))
    snapshot_ready = bool(warmup.get("snapshot_ready", False))
    if not market_ready:
        headline = (
            "WARMING UP"
            if not snapshot_ready
            else "WARMING UP PROFILES"
        )
        return ("warming_up", headline, _progress_detail(warmup))
    if open_trade is not None:
        direction = str(open_trade.get("direction") or "").upper()
        stake = open_trade.get("stake")
        expiry = _number(open_trade.get("expiry_time"))
        remaining = None if expiry is None else max(0, int(round(expiry - now)))
        detail = f"{direction} ${stake:g} open" if isinstance(stake, (int, float)) else f"{direction} open"
        if remaining is not None:
            detail += f" • expires in {remaining}s"
        return (
            "live_trading" if mode == "LIVE" else "trading",
            f"{mode} TRADE OPEN",
            detail,
        )
    rejection = warmup.get("_rejection") if isinstance(warmup, Mapping) else None
    reason = ""
    if isinstance(rejection, Mapping):
        reason = str(rejection.get("reason") or rejection.get("gate") or "")
    detail = "Warm-up complete; waiting for an eligible signal."
    if reason:
        detail = f"Warm-up complete; waiting: {reason}."
    return (
        "ready_waiting_event",
        f"{mode} READY",
        detail,
    )


def build_operator_status(
    *,
    payload: Mapping[str, Any],
    session_stats: SessionStats,
    lanes: List[Any],
    client: Any = None,
    schedules: Optional[Mapping[str, Any]] = None,
    events: Optional[List[Mapping[str, Any]]] = None,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Compact popup document built from the runner's heartbeat payload."""

    moment = time.time() if now is None else float(now)
    session_stats.observe_balance(payload.get("balance"))
    schedule_map = dict(schedules or {})
    lane_blocks: List[Dict[str, Any]] = []
    for lane in lanes:
        plan = getattr(lane, "plan", None)
        symbol = getattr(plan, "symbol", None) or "?"
        lane_blocks.append(
            lane_operator_status(
                lane,
                now=moment,
                schedule=schedule_map.get(symbol),
            )
        )
    primary = lane_blocks[0] if lane_blocks else {}
    warmup = dict(primary.get("warmup") or {})
    warmup["_rejection"] = primary.get("rejection")
    portfolio = payload.get("portfolio") or {}
    guard = portfolio.get("guard") if isinstance(portfolio, Mapping) else {}
    halt = _halt_summary(payload, guard)
    open_count = int(
        (portfolio.get("open_trades") if isinstance(portfolio, Mapping) else 0)
        or (1 if payload.get("active_trade") else 0)
    )
    counters = payload.get("counters") if isinstance(payload.get("counters"), Mapping) else {}
    ticks = int(
        payload.get("ticks")
        if payload.get("ticks") is not None
        else sum(lane.get("ticks", 0) for lane in lane_blocks)
    )
    signals = int(
        payload.get("signals")
        if payload.get("signals") is not None
        else sum(lane.get("signals", 0) for lane in lane_blocks)
    )
    open_trade = primary.get("active_trade")
    schedule = _schedule_block(schedule_map.get(primary.get("symbol")), moment)
    state, headline, detail = _overall_state(
        payload=payload,
        lanes=lane_blocks,
        warmup=warmup,
        open_trade=open_trade if isinstance(open_trade, Mapping) else None,
        schedule=schedule,
        now=moment,
    )
    session = session_stats.to_dict(
        open_trades=open_count,
        ticks=ticks,
        signals=signals,
        now=moment,
    )
    live_day = payload.get("live_day")
    if not isinstance(live_day, Mapping):
        execution = payload.get("execution")
        if isinstance(execution, Mapping):
            live_day = execution.get("live_day")
    if not isinstance(live_day, Mapping):
        live_day = None
    account = payload.get("account") or {}
    extension = (
        extension_diagnostics(client, now=moment)
        if client is not None
        else {
            "bridge_connected": False,
            "clients": 0,
            "last_capture_age_seconds": None,
            "frames_total": 0,
            "page_clients": [],
        }
    )
    recent_events = [dict(event) for event in list(events or [])]
    if halt["active"]:
        recent_events = [
            event
            for event in recent_events[-11:]
            if event.get("kind") != "trading_halted"
        ]
        blocker = {
            "t": datetime.fromtimestamp(moment, timezone.utc).isoformat(),
            "kind": "trading_halted",
            "reason": halt["reason"],
            "scope": halt["scope"],
            "source": halt["source"],
            "halted_at": halt["halted_at"],
        }
        if halt["run_id"] is not None:
            blocker["run_id"] = halt["run_id"]
        if halt["stale_previous_run"]:
            blocker["stale_previous_run"] = True
        recent_events.append(blocker)
    else:
        recent_events = recent_events[-12:]
    return {
        "schema_version": 1,
        "updated_at": moment,
        "run_id": payload.get("run_id") or session_stats.run_id,
        "runner_status": payload.get("status") or "running",
        "mode": payload.get("mode") or session_stats.mode,
        "pid": payload.get("pid"),
        "port": payload.get("port"),
        "account_name": payload.get("account_name"),
        "account_kind": payload.get("account_kind"),
        "signal_set": payload.get("signal_set"),
        "lane_set_name": payload.get("lane_set_name") or payload.get("lane_set"),
        "lane_set_path": payload.get("lane_set_path"),
        "lane_set_sha256": payload.get("lane_set_sha256"),
        "lane_selection_source": payload.get("lane_selection_source"),
        "excluded_lanes": list(payload.get("excluded_lanes") or []),
        "lanes_selected": list(
            payload.get("lanes_selected") or []
        ),
        "configured_max_open_trades": payload.get("configured_max_open_trades"),
        "halted": bool(halt["active"]),
        "halt_reason": halt["reason"],
        "halt_scope": halt["scope"],
        "halt_source": halt["source"],
        "halt_run_id": halt["run_id"],
        "halted_at": halt["halted_at"],
        "halt_stale_previous_run": bool(halt["stale_previous_run"]),
        "blocking": dict(halt) if halt["active"] else None,
        "signal_mode": payload.get("signal_mode"),
        "stake_mode": payload.get("stake_mode"),
        "started_at": payload.get("started_at"),
        "asset": payload.get("asset"),
        "active_id": payload.get("active_id"),
        "account": dict(account) if isinstance(account, Mapping) else {},
        "balance": _finite_round(payload.get("balance"), 2),
        "payout": _finite_round(payload.get("payout"), 4),
        "payout_percent": round(float(payload.get("payout") or 0.0) * 100)
        if payload.get("payout") is not None
        else None,
        "stake": _finite_round(payload.get("stake"), 2),
        "martingale_level": primary.get("martingale_level"),
        "stake_policy": payload.get("stake_policy"),
        "min_payout": payload.get("min_payout"),
        "kill_switch_path": guard.get("kill_switch_path")
        if isinstance(guard, Mapping)
        else None,
        "state": state,
        "headline": headline,
        "detail": detail,
        "market": {
            **schedule,
            "symbol": primary.get("symbol"),
            "block_reason": primary.get("block_reason"),
        },
        "warmup": {
            key: value
            for key, value in warmup.items()
            if key != "_rejection"
        },
        "rejection": primary.get("rejection"),
        "session": session,
        "live_day": dict(live_day) if isinstance(live_day, Mapping) else None,
        "open_trade": open_trade if isinstance(open_trade, Mapping) else None,
        "lane": primary,
        "lanes": lane_blocks,
        "extension": extension,
        "collectors": [
            dict(item)
            for item in (payload.get("collectors") or [])
            if isinstance(item, Mapping)
        ],
        "collection": (
            dict(payload.get("collection") or {})
            if isinstance(payload.get("collection"), Mapping)
            else {}
        ),
        "events": recent_events,
        "counts": {
            "ticks": ticks,
            "signals": signals,
            "trades": int(payload.get("trades") or 0),
            "settlements": int(payload.get("settlements") or 0),
            "stale_ticks": int(payload.get("stale_ticks") or 0),
        },
    }
