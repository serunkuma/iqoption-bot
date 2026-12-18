"""Graceful shutdown, final status, and feed watchdog."""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from engines.storage.journals import RunJournals
from engines.storage.runs import RunStore
from engines.telemetry.status import StatusReporter
from engines.runtime.session import RunSession
from runner import (
    FEED_GAP_WARN_SECONDS,
    FEED_STOP_SECONDS,
    StopController,
    _heartbeat_loop,
    _lane_worker,
    _next_tick_or_stop,
)
from tests.paper_helpers import write_settings


class FakeFeed:
    async def next_tick(self):
        await asyncio.sleep(3600)
        return None


class FakeRuntime:
    def __init__(self, last_tick_time: float | None) -> None:
        self.last_tick_time = last_tick_time
        self.stale_tick_count = 0
        self.readiness = {"snapshot_ready": True}
        self.state = SimpleNamespace(payout_rate=0.86)


class FakeExecution:
    def __init__(self, settlement=None, active_trade=None) -> None:
        self._settlement = settlement
        self.active_trade = active_trade

    def pop_settlement(self):
        settlement, self._settlement = self._settlement, None
        return settlement


class FakeStatus:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []
        self.heartbeats: list[dict] = []

    def event(self, kind: str, **fields) -> None:
        self.events.append((kind, dict(fields)))

    def heartbeat(self, payload) -> None:
        self.heartbeats.append(dict(payload))


def fake_lane(symbol: str, age_seconds: float, execution=None):
    return SimpleNamespace(
        plan=SimpleNamespace(
            symbol=symbol,
            lane=SimpleNamespace(package=None),
        ),
        runtime=FakeRuntime(time.time() - age_seconds),
        execution=execution or FakeExecution(),
        counters={},
        failed=False,
        feed=SimpleNamespace(stats={"accepted": 0}),
    )


class StopControllerTest(unittest.IsolatedAsyncioTestCase):
    async def test_request_sets_reason_and_event(self) -> None:
        stop = StopController()
        self.assertFalse(stop.event.is_set())
        stop.request("feed_stalled")
        self.assertTrue(stop.event.is_set())
        self.assertEqual("feed_stalled", stop.reason)

    async def test_next_tick_returns_stopped_when_event_fires(self) -> None:
        stop = StopController()
        task = asyncio.create_task(_next_tick_or_stop(FakeFeed(), stop))
        await asyncio.sleep(0.01)
        stop.request("ctrl_c")
        tick, stopped = await asyncio.wait_for(task, timeout=1.0)
        self.assertIsNone(tick)
        self.assertTrue(stopped)

    async def test_lane_worker_exits_on_stop_before_a_tick(self) -> None:
        stop = StopController()
        stop.request("ctrl_c")
        lane = SimpleNamespace(
            plan=SimpleNamespace(symbol="US2000_N", settings=None),
            runtime=FakeRuntime(time.time()),
            execution=FakeExecution(),
            feed=FakeFeed(),
            counters={},
            tick_store=None,
            bar_size=None,
            failed=False,
        )
        journals = SimpleNamespace(ticks=None, signals=None)
        status = FakeStatus()
        await asyncio.wait_for(
            _lane_worker(lane, SimpleNamespace(), journals, status, stop=stop),
            timeout=1.0,
        )
        self.assertFalse(lane.failed)


class ShutdownSummaryTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_finish_writes_summary_final_status_and_reason(self) -> None:
        settings = write_settings(
            self.root,
            mode="paper",
            reporting={"enabled": True, "markdown": True, "html": True},
        )
        run_store = RunStore(self.root / "runs", "run-1")
        journals = RunJournals(run_store.run_dir, include_ticks=False)
        status = StatusReporter(run_store, __import__("logging").getLogger("t"))
        session = RunSession(
            settings=settings,
            lane=None,
            calibration=None,
            run_id="run-1",
            run_store=run_store,
            journals=journals,
            status=status,
            payload={
                "run_id": "run-1",
                "mode": "paper",
                "started_at": "2026-12-14T12:00:00+00:00",
                "asset": {"symbol": "US2000_N"},
            },
            ledger=None,
        )
        session.write()
        session.finish(
            failed=False,
            archive=None,
            readiness={"snapshot_ready": True},
            shutdown_reason="ctrl_c",
        )
        summary = json.loads((run_store.run_dir / "summary.json").read_text())
        self.assertEqual("ctrl_c", summary["shutdown_reason"])
        self.assertEqual("finished", summary["status"])
        self.assertGreaterEqual(summary["runtime_seconds"], 0.0)
        final_status = json.loads((run_store.run_dir / "status.json").read_text())
        self.assertEqual("finished", final_status["status"])
        self.assertEqual("ctrl_c", final_status["shutdown_reason"])
        report = json.loads((run_store.run_dir / "report.json").read_text())
        self.assertEqual("ctrl_c", report["metadata"]["shutdown_reason"])


class HeartbeatWatchdogTest(unittest.IsolatedAsyncioTestCase):
    async def test_all_lanes_stalled_waits_for_recovery(self) -> None:
        settings = SimpleNamespace(
            telemetry=SimpleNamespace(heartbeat_seconds=0.01),
            mode="live",
            asset=SimpleNamespace(symbol="US2000_N", active_id=1473),
            symbols=["US2000_N"],
        )
        lanes = [fake_lane("US2000_N", FEED_STOP_SECONDS + 10)]
        stop = StopController()
        status = FakeStatus()
        task = asyncio.create_task(
            _heartbeat_loop(settings, lanes, status, run_id="r", stop=stop)
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(stop.event.is_set(), "a silent feed must not stop the run")
        self.assertTrue(lanes[0].feed_waiting)
        self.assertTrue(lanes[0].stalled)
        self.assertTrue(any(kind == "feed_stalled" for kind, _ in status.events))

    async def test_heartbeat_drains_a_settlement_without_ticks(self) -> None:
        trade = SimpleNamespace(
            trade_id="t1",
            mode="live",
            outcome="win",
            status="settled",
            profit=8.6,
            settlement_source="broker",
            late_seconds=0.0,
        )
        settlement = SimpleNamespace(trade=trade)
        lane = fake_lane("US2000_N", 0.0, execution=FakeExecution(settlement))
        settings = SimpleNamespace(
            telemetry=SimpleNamespace(heartbeat_seconds=0.01),
            mode="live",
            asset=SimpleNamespace(symbol="US2000_N", active_id=1473),
            symbols=["US2000_N"],
        )
        status = FakeStatus()
        task = asyncio.create_task(
            _heartbeat_loop(settings, [lane], status, run_id="r")
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(1, lane.counters["settlements"])
        self.assertTrue(any(kind == "settlement" for kind, _ in status.events))

    async def test_heartbeat_counts_unresolved_separately(self) -> None:
        trade = SimpleNamespace(
            trade_id="t1",
            mode="demo",
            outcome=None,
            status="unresolved_broker",
            profit=None,
            settlement_source="unresolved_broker",
            late_seconds=0.0,
        )
        settlement = SimpleNamespace(trade=trade, settled=False)
        lane = fake_lane("US2000_N", 0.0, execution=FakeExecution(settlement))
        settings = SimpleNamespace(
            telemetry=SimpleNamespace(heartbeat_seconds=0.01),
            mode="demo",
            asset=SimpleNamespace(symbol="US2000_N", active_id=1473),
            symbols=["US2000_N"],
        )
        status = FakeStatus()
        task = asyncio.create_task(
            _heartbeat_loop(settings, [lane], status, run_id="r")
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(1, lane.counters["unresolved"])
        self.assertEqual(0, lane.counters.get("settlements", 0))

    async def test_heartbeat_records_feed_gap_and_resume(self) -> None:
        lane = fake_lane("US2000_N", FEED_GAP_WARN_SECONDS + 5.0)
        settings = SimpleNamespace(
            telemetry=SimpleNamespace(heartbeat_seconds=0.01),
            mode="demo",
            asset=SimpleNamespace(symbol="US2000_N", active_id=1473),
            symbols=["US2000_N"],
        )
        status = FakeStatus()
        task = asyncio.create_task(
            _heartbeat_loop(settings, [lane], status, run_id="r")
        )
        try:
            await asyncio.sleep(0.05)
            self.assertTrue(any(kind == "feed_gap" for kind, _ in status.events))
            lane.runtime.last_tick_wall_time = time.time()
            await asyncio.sleep(0.05)
            self.assertTrue(
                any(kind == "feed_resumed" for kind, _ in status.events)
            )
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task


if __name__ == "__main__":
    unittest.main()
