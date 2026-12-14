"""Signal runtime: Data Engine plus exactly one signal engine.

The runtime is engine-agnostic. It owns the tick stream, the candle history,
the candidate ledger, and the stale-tick guard; the trigger is injected from
``engines.signal.lane``. Both engines expose the same trigger surface:

- ``update_from_context(tick, state)``
- ``generate_signal(tick=..., state=...)``
"""

from __future__ import annotations

import logging
import time
from typing import Any, Optional

from engines.contracts import Candle, RuntimeState, Signal, TickData
from engines.data.engine import DataEngine
from engines.signal.calibration import tick_size
from engines.utils.time_provider import update_broker_time

from settings import Settings

CANDLE_BUFFER_SIZE = 15
LOGGER = logging.getLogger("iqoption_bot.signal")


class SignalRuntime:
    """Thin IQ adapter around one owned signal engine."""

    def __init__(
        self,
        settings: Settings,
        calibration: Any,
        trigger: Any,
        *,
        candidate_ledger: Optional[Any] = None,
        run_id: str,
    ) -> None:
        self.settings = settings
        self.calibration = calibration
        self.trigger = trigger
        self.asset = settings.asset.symbol
        self._candidate_ledger = candidate_ledger
        self._last_tick_time: Optional[float] = None
        self._last_tick_wall_time: Optional[float] = None
        self._stale_ticks = 0

        self.data_engine = DataEngine(
            asset=self.asset,
            event_bus=None,
            event_min_tick_size=tick_size(calibration, self.asset),
        )
        self.data_engine.on_candle_closed = self._on_candle_closed
        self.state = RuntimeState(
            asset=self.asset,
            is_running=True,
            run_id=run_id,
            run_source=settings.mode,
        )
        self.state.min_candles_required = 2
        self.state.payout_rate = float(settings.execution.payout or 0.0)
        if candidate_ledger is not None:
            self.state.candidate_sink = candidate_ledger.record

    @property
    def snapshot(self) -> Any:
        return self.state.data_feature_snapshot

    @property
    def readiness(self) -> Optional[dict[str, Any]]:
        snapshot = self.state.data_feature_snapshot
        if snapshot is None:
            return None
        return snapshot.readiness.to_dict()

    @property
    def stale_tick_count(self) -> int:
        return self._stale_ticks

    @property
    def last_tick_time(self) -> Optional[float]:
        return self._last_tick_time

    @property
    def last_tick_wall_time(self) -> Optional[float]:
        """Local receipt time of the last accepted tick (watchdog clock)."""

        return self._last_tick_wall_time

    def set_payout(self, payout: float) -> None:
        """Update the payout the signal engines gate against."""
        self.state.payout_rate = float(payout)

    def seed_candles(self, candles: Any, *, now: Optional[float] = None) -> None:
        """Seed completed candles from broker history; tick profiles stay live."""
        if candles:
            self.data_engine.seed_signal_history(candles, now=now)

    def on_tick(self, tick: TickData) -> Optional[Signal]:
        if not isinstance(tick, TickData):
            raise TypeError("tick must be TickData")
        price = float(tick.current_price)
        if price <= 0 or tick.timestamp_ms <= 0:
            return None
        tick_time = tick.timestamp_ms / 1000.0
        if self._last_tick_time is not None and tick_time < self._last_tick_time:
            self._stale_ticks += 1
            return None
        self._last_tick_time = tick_time
        self._last_tick_wall_time = time.time()

        update_broker_time(tick.timestamp_ms)
        snapshot = self.data_engine.on_tick(price=price, timestamp=tick_time)
        self.state.data_feature_snapshot = snapshot
        self.state.current_tick = tick

        if self._candidate_ledger is not None:
            self._candidate_ledger.on_tick(tick_time, price)

        self.trigger.update_from_context(tick, self.state)
        if not self.state.can_evaluate():
            return None
        signal = self.trigger.generate_signal(tick=tick, state=self.state)
        if signal is None:
            return None
        expires_at = float(signal.signal_expires_at or 0.0)
        if expires_at > 0 and tick_time > expires_at:
            return None
        return signal

    def reset_market_state(self) -> None:
        """Start a fresh market-data window after a feed stall or page reload.

        Account state, the active position, journals, the ledger and the
        re-entry policy's realized-loss state are preserved. Only pre-gap
        market features/history are discarded so stale microstructure cannot
        reach the signal engine.
        """

        self.data_engine = DataEngine(
            asset=self.asset,
            event_bus=None,
            event_min_tick_size=tick_size(self.calibration, self.asset),
        )
        self.data_engine.on_candle_closed = self._on_candle_closed
        self.state.data_feature_snapshot = None
        self.state.candle_buffer.clear()
        self.state.tick_history.clear()
        self.state.last_trade_block_reason = None
        reset = getattr(self.trigger, "reset_runtime_state", None)
        if not callable(reset):
            reset = getattr(self.trigger, "reset", None)
        if callable(reset):
            reset()

    def on_settlement(self, settlement: Any) -> None:
        """Forward a settled trade to the trigger's sequence state."""

        trade = getattr(settlement, "trade", None)
        if trade is None:
            return
        callback = getattr(self.trigger, "on_trade_settled", None)
        if not callable(callback):
            return
        try:
            callback(trade)
        except Exception:
            LOGGER.exception("Trigger settlement hook failed")

    def shutdown(
        self,
        timestamp: float,
        *,
        finalize: bool = True,
    ) -> Optional[Any]:
        archive = None
        if finalize and hasattr(self.trigger, "finalize_online_session"):
            try:
                archive = self.trigger.finalize_online_session()
            except Exception:
                LOGGER.exception("Event session finalization failed")
        if self._candidate_ledger is not None:
            try:
                self._candidate_ledger.close()
            except Exception:
                LOGGER.exception("Candidate ledger close failed")
        return archive

    def _on_candle_closed(self, candle: Any) -> None:
        self.state.candle_buffer.append(
            Candle(
                open=float(candle.open),
                high=float(candle.high),
                low=float(candle.low),
                close=float(candle.close),
                volume_proxy=float(getattr(candle, "tick_count", 0) or 0),
                timestamp=float(candle.start_timestamp),
                tick_count=int(getattr(candle, "tick_count", 0) or 0),
            )
        )
        if len(self.state.candle_buffer) > CANDLE_BUFFER_SIZE:
            self.state.candle_buffer.pop(0)
