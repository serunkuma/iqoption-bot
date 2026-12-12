"""Event signal runtime: DataEngine + TriggerEngine for one paper asset."""

from __future__ import annotations

import logging
from typing import Any, Optional

from pocket_core.contracts import Candle, RuntimeState, Signal, TickData
from pocket_core.data.engine import DataEngine
from pocket_core.signal.event_driven.calibration import EventDrivenCalibration
from pocket_core.signal.event_driven.trigger import TriggerEngine
from pocket_core.utils.time_provider import update_broker_time

from iqoption_bot.settings import Settings

CANDLE_BUFFER_SIZE = 15
LOGGER = logging.getLogger("iqoption_bot.signal")


class EventSignalRuntime:
    """Thin IQ adapter around the vendored event model."""

    def __init__(
        self,
        settings: Settings,
        calibration: EventDrivenCalibration,
        *,
        candidate_ledger: Optional[Any] = None,
        run_id: str,
    ) -> None:
        self.settings = settings
        self.calibration = calibration
        self.asset = settings.asset.pocket_asset
        self._candidate_ledger = candidate_ledger
        self._last_tick_time: Optional[float] = None
        self._stale_ticks = 0

        self.data_engine = DataEngine(
            asset=self.asset,
            event_bus=None,
            event_min_tick_size=calibration.min_tick_size(self.asset),
        )
        self.data_engine.on_candle_closed = self._on_candle_closed
        self.trigger = TriggerEngine(settings=settings, calibration=calibration)
        self.state = RuntimeState(
            asset=self.asset,
            is_running=True,
            run_id=run_id,
            run_source="paper",
        )
        self.state.min_candles_required = 2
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

    def shutdown(
        self,
        timestamp: float,
        *,
        finalize: bool = True,
    ) -> Optional[Any]:
        archive = None
        try:
            self._flush_chain_safe(float(timestamp))
        except Exception:
            LOGGER.exception("Chain flush failed during shutdown")
        if finalize:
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

    def _flush_chain_safe(self, timestamp: float) -> None:
        """Flush pending chain labels without the vendored key-unpacking bug.

        The vendored ``TriggerEngine.flush_chain`` iterates
        ``_chain_states`` whose keys are ``(asset, source)`` tuples but passes
        the tuple as the asset. This adapter applies the intended behavior
        without editing the generated snapshot.
        """
        chain_states = getattr(self.trigger, "_chain_states", {})
        for (asset, _source), chain_state in chain_states.items():
            for row in chain_state.labeler.flush(float(timestamp)):
                if chain_state.settings.memory_append:
                    chain_state.store.append(asset, row)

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
