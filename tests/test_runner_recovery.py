"""Non-stop runner recovery: schedule wait, stale feed, page reload."""

from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import runner
from engines.contracts import RuntimeState
from engines.execution.blitz import BlitzExecutionEngine
from engines.market.schedule import TradingSchedule
from tests.paper_helpers import write_settings
from tests.test_execution_blitz import FakeBrokerClient
from tests.test_shutdown import FakeStatus, fake_lane
from iqoption_api.models import Balance


def _schedule(*, open_market: bool) -> TradingSchedule:
    if open_market:
        weekly = {
            day: [["00:00", "24:00"]]
            for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
        }
    else:
        weekly = {day: [] for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")}
    return TradingSchedule.from_mapping(
        {"timezone_offset_hours": 0.0, "entry_buffer_seconds": 0, "weekly": weekly}
    )


class _RecordingClient:
    def __init__(self, *, connected: bool = True) -> None:
        self.calls: list[int | None] = []
        self.bridge = SimpleNamespace(clients={object()} if connected else set())

    async def request_page_reload(self, *, active_id=None) -> bool:
        if not self.bridge.clients:
            return False
        self.calls.append(active_id)
        return True


class FeedRecoveryTest(unittest.IsolatedAsyncioTestCase):
    def _settings(self, *, open_market: bool = True):
        schedule = _schedule(open_market=open_market)
        return SimpleNamespace(
            telemetry=SimpleNamespace(heartbeat_seconds=0.01),
            mode="live",
            asset=SimpleNamespace(
                symbol="US2000_N", active_id=1473, schedule=schedule
            ),
            symbols=["US2000_N"],
        )

    def _lane(self, *, age: float, open_market: bool = True, **attrs):
        settings = self._settings(open_market=open_market)
        lane = fake_lane("US2000_N", age)
        lane.plan = SimpleNamespace(
            symbol="US2000_N",
            lane=SimpleNamespace(package=None),
            settings=SimpleNamespace(asset=settings.asset),
        )
        for key, value in attrs.items():
            setattr(lane, key, value)
        return lane

    async def _run_heartbeat(self, settings, lanes, status, stop, client=None):
        task = asyncio.create_task(
            runner._heartbeat_loop(
                settings,
                lanes,
                status,
                run_id="r",
                stop=stop,
                client=client,
            )
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_reload_requested_when_open_flat_and_connected(self) -> None:
        settings = self._settings()
        lane = self._lane(age=runner.FEED_RELOAD_SECONDS + 5)
        client = _RecordingClient()
        stop = runner.StopController()
        status = FakeStatus()
        await self._run_heartbeat(settings, [lane], status, stop, client=client)
        self.assertEqual([1473], client.calls)
        self.assertEqual(1, lane.reload_attempts)
        self.assertTrue(lane.feed_waiting)
        self.assertFalse(stop.event.is_set())
        self.assertTrue(
            any(kind == "page_reload_requested" for kind, _ in status.events)
        )

    async def test_no_reload_while_a_position_is_open(self) -> None:
        settings = self._settings()
        lane = self._lane(age=runner.FEED_RELOAD_SECONDS + 5)
        lane.execution.active_trade = SimpleNamespace(trade_id="open-1")
        client = _RecordingClient()
        stop = runner.StopController()
        await self._run_heartbeat(settings, [lane], FakeStatus(), stop, client=client)
        self.assertEqual([], client.calls)
        self.assertEqual(0, getattr(lane, "reload_attempts", 0))
        self.assertFalse(stop.event.is_set())

    async def test_no_reload_when_extension_disconnected(self) -> None:
        settings = self._settings()
        lane = self._lane(age=runner.FEED_RELOAD_SECONDS + 5)
        client = _RecordingClient(connected=False)
        stop = runner.StopController()
        await self._run_heartbeat(settings, [lane], FakeStatus(), stop, client=client)
        self.assertEqual([], client.calls)
        self.assertEqual(0, getattr(lane, "reload_attempts", 0))
        self.assertFalse(stop.event.is_set())

    async def test_scheduled_closure_warns_not_and_sends_no_reload(self) -> None:
        settings = self._settings(open_market=False)
        lane = self._lane(age=runner.FEED_STOP_SECONDS + 10, open_market=False)
        client = _RecordingClient()
        stop = runner.StopController()
        status = FakeStatus()
        await self._run_heartbeat(settings, [lane], status, stop, client=client)
        self.assertEqual([], client.calls)
        self.assertFalse(lane.feed_waiting)
        self.assertFalse(stop.event.is_set())
        self.assertFalse(any(kind == "feed_stalled" for kind, _ in status.events))

    async def test_max_reloads_enters_manual_recovery_without_stopping(self) -> None:
        settings = self._settings()
        lane = self._lane(
            age=runner.FEED_RELOAD_SECONDS + 5,
            reload_attempts=runner.FEED_MAX_RELOADS,
        )
        client = _RecordingClient()
        stop = runner.StopController()
        status = FakeStatus()
        await self._run_heartbeat(settings, [lane], status, stop, client=client)
        self.assertEqual([], client.calls)
        self.assertTrue(lane.needs_manual_recovery)
        self.assertFalse(stop.event.is_set())
        self.assertTrue(any(kind == "recovery_exhausted" for kind, _ in status.events))


class ClosedMarketStartTest(unittest.IsolatedAsyncioTestCase):
    async def test_blitz_start_defers_payout_when_market_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            calibration = root / "config" / "cycle.json"
            calibration.parent.mkdir(parents=True)
            calibration.write_text(
                '{"mode": "rule", "trigger_mode": "bar", "payout_floor": 0.86}',
                encoding="utf-8",
            )
            settings = write_settings(
                root,
                mode="live",
                payout=None,
                active_id=1473,
                engine="cycle_driven",
                calibration_path=str(calibration),
                asset={
                    "active_id": 1473,
                    "symbol": "US2000_N",
                    "display_name": "US 2000 index",
                },
                execution={
                    "stake": 5.0,
                    "demo_only": False,
                    "live_balance_id": 1178575504,
                    "min_payout": 86,
                },
            )
            closed = _schedule(open_market=False)
            settings = replace(
                settings, asset=replace(settings.asset, schedule=closed)
            )
            client = FakeBrokerClient(payout=None, balance_type=2)
            client.balance_value = Balance(
                id=1178575504, amount=49.82, currency="USD", type=2
            )
            events: list[tuple[str, dict]] = []
            engine = BlitzExecutionEngine(
                settings,
                client,
                RuntimeState(asset="US2000_N", is_running=True),
                active_id=1473,
                run_id="closed-start",
                event_sink=lambda kind, fields: events.append((kind, dict(fields))),
                demo=False,
                balance_id=1178575504,
            )
            await engine.start()
            try:
                self.assertIsNone(engine._payout_percent)
                self.assertIsNone(engine._payout_seen_at)
                self.assertTrue(any(kind == "payout_deferred" for kind, _ in events))
            finally:
                await engine.close(time.time())


class PageReloadCommandTest(unittest.IsolatedAsyncioTestCase):
    async def test_client_reload_command_names_owner_active_id(self) -> None:
        from iqoption_api.client import IQClient

        client = IQClient()
        captured: dict = {}

        async def fake_send_one(message, *, active_id=None, client_id=None):
            captured["message"] = dict(message)
            captured["active_id"] = active_id
            return 1

        client.bridge.send_one = fake_send_one  # type: ignore[method-assign]
        sent = await client.request_page_reload(active_id=1473)
        self.assertTrue(sent)
        self.assertEqual(1473, captured["active_id"])
        self.assertEqual("reload_tab", captured["message"]["action"])
        self.assertEqual("IQ_COMMAND", captured["message"]["source"])


class FeedStateResetTest(unittest.TestCase):
    def test_runtime_reset_clears_market_state_but_not_position(self) -> None:
        from engines.contracts import TickData
        from engines.signal.event_driven.calibration import EventDrivenCalibration
        from engines.signal.event_driven.trigger import TriggerEngine
        from engines.signal.runtime import SignalRuntime

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = write_settings(root, signal={"engine": "event_driven"})
            calibration = EventDrivenCalibration.load()
            trigger = TriggerEngine(settings=settings, calibration=calibration)
            runtime = SignalRuntime(
                settings, calibration, trigger, run_id="reset-test"
            )
            base = 1_700_000_000.0 - (1_700_000_000.0 % 60.0)
            for second in range(0, 9 * 60):
                runtime.on_tick(
                    TickData(
                        current_price=100.0 + second * 0.001,
                        previous_price=100.0 + second * 0.001,
                        timestamp_ms=int((base + second) * 1000),
                        asset="BTCUSD_otc",
                        sequence=second + 1,
                    )
                )
            self.assertIsNotNone(runtime.snapshot)
            old_engine = runtime.data_engine
            runtime.reset_market_state()
            self.assertIsNot(runtime.data_engine, old_engine)
            self.assertIsNone(runtime.state.data_feature_snapshot)
            self.assertEqual([], list(runtime.state.candle_buffer))
            self.assertEqual([], list(runtime.state.tick_history))
            # The next tick starts a fresh snapshot window, not the old one.
            runtime.on_tick(
                TickData(
                    current_price=101.0,
                    previous_price=101.0,
                    timestamp_ms=int((base + 20 * 60) * 1000),
                    asset="BTCUSD_otc",
                    sequence=1000,
                )
            )
            self.assertIsNone(runtime.snapshot)
            self.assertIsNone(runtime.readiness)


if __name__ == "__main__":
    unittest.main()
