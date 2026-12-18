"""Operator status: session stats, warm-up progress, status push, reload ack."""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

import runner
from engines.contracts import TickData
from engines.signal.event_driven.calibration import EventDrivenCalibration
from engines.signal.event_driven.trigger import TriggerEngine
from engines.signal.runtime import SignalRuntime
from engines.telemetry.operator import SessionStats, build_operator_status
from iqoption_api.transport import ExtensionBridge
from tests.paper_helpers import write_settings
from tests.test_shutdown import FakeStatus


class SessionStatsTest(unittest.TestCase):
    def _trade(self, **overrides):
        values = dict(
            trade_id="t1",
            mode="live",
            direction="PUT",
            stake=5.0,
            payout=0.86,
            entry_price=2627.45,
            expiry_time=100_060.0,
            broker_option_id=14542173454,
            outcome="win",
            profit=4.3,
            status="settled",
        )
        values.update(overrides)
        return SimpleNamespace(**values)

    def test_open_and_settlement_stats_are_scoped_to_session(self) -> None:
        stats = SessionStats(run_id="r1", mode="live", started_at=1000.0)
        stats.observe_balance(50.0)
        stats.record_trade_open(self._trade(), now=1001.0)
        stats.record_settlement(self._trade(), now=1061.0)
        stats.record_trade_open(self._trade(trade_id="t2"), now=1062.0)
        stats.record_settlement(
            self._trade(trade_id="t2", outcome="loss", profit=-5.0), now=1122.0
        )
        stats.record_trade_open(self._trade(trade_id="t3"), now=1123.0)
        stats.record_settlement(
            self._trade(trade_id="t3", outcome="draw", profit=0.0), now=1183.0
        )
        stats.observe_balance(49.3)
        payload = stats.to_dict(open_trades=0, ticks=400, signals=3, now=1183.0)
        self.assertEqual(3, payload["trades_opened"])
        self.assertEqual(3, payload["settled"])
        self.assertEqual(1, payload["wins"])
        self.assertEqual(1, payload["losses"])
        self.assertEqual(1, payload["draws"])
        # Draws are excluded from the decided win rate.
        self.assertEqual(0.5, payload["win_rate"])
        self.assertAlmostEqual(-0.7, payload["net_pnl"])
        self.assertEqual(15.0, payload["staked"])
        self.assertEqual(1, payload["max_losing_streak"])
        self.assertEqual(0, payload["losing_streak"])
        self.assertEqual(50.0, payload["starting_balance"])
        self.assertEqual(49.3, payload["current_balance"])
        self.assertEqual(-0.7, payload["balance_change"])
        self.assertEqual("draw", payload["last_trade"]["outcome"])
        self.assertEqual(183.0, payload["runtime_seconds"])
        self.assertEqual(400, payload["ticks"])
        self.assertEqual(3, payload["signals"])

    def test_balance_defaults_starting_balance_once(self) -> None:
        stats = SessionStats(run_id="r1", mode="paper", started_at=0.0)
        stats.observe_balance(None)
        self.assertIsNone(stats.starting_balance)
        stats.observe_balance(10.0)
        stats.observe_balance(12.0)
        self.assertEqual(10.0, stats.starting_balance)
        self.assertEqual(12.0, stats.current_balance)
        self.assertEqual(12.0, stats.balance_high)
        self.assertEqual(10.0, stats.balance_low)


class WarmupProgressTest(unittest.TestCase):
    def _runtime(self, root: Path) -> SignalRuntime:
        settings = write_settings(root, signal={"engine": "event_driven"})
        calibration = EventDrivenCalibration.load()
        trigger = TriggerEngine(settings=settings, calibration=calibration)
        return SignalRuntime(settings, calibration, trigger, run_id="warm-test")

    def test_warmup_progress_advances_and_resets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime = self._runtime(Path(tmp))
            initial = runtime.warmup_status(now=1_700_000_000.0)
            self.assertFalse(initial["snapshot_ready"])
            self.assertFalse(initial["market_ready"])
            self.assertEqual(0, initial["completed_candles"])
            self.assertEqual(8, initial["required_candles"])
            self.assertIsNone(initial["eta_seconds"])

            base = 1_700_000_000.0 - (1_700_000_000.0 % 60.0)
            for second in range(0, 9 * 60):
                price = 100.0 + ((second * 7) % 50) * 0.05
                runtime.on_tick(
                    TickData(
                        current_price=price,
                        previous_price=price,
                        timestamp_ms=int((base + second) * 1000),
                        asset="BTCUSD_otc",
                        sequence=second + 1,
                    )
                )
            progress = runtime.warmup_status(now=base + 9 * 60)
            self.assertEqual(8, progress["completed_candles"])
            self.assertTrue(progress["snapshot_ready"])
            self.assertTrue(progress["market_ready"])
            self.assertEqual("", progress["warmup_reason"])
            self.assertEqual(0.0, progress["eta_seconds"])
            fields = runner._readiness_fields(runtime)
            self.assertEqual(8, fields["completed_candles"])
            self.assertTrue(fields["market_ready"])

            runtime.reset_market_state()
            reset = runtime.warmup_status(now=base + 9 * 60)
            self.assertEqual(0, reset["completed_candles"])
            self.assertFalse(reset["snapshot_ready"])
            self.assertFalse(reset["market_ready"])
            self.assertEqual("candles_warming", reset["warmup_reason"])


def _fake_lane(symbol: str = "US2000_N", *, warmup: dict | None = None, trade=None):
    warmup_payload = {
        "completed_candles": 6,
        "required_candles": 8,
        "covered_candles": 5,
        "required_covered_candles": 7,
        "forming_ticks": 12,
        "snapshot_ready": False,
        "market_ready": False,
        "tick_profiles_ready": False,
        "warmup_reason": "candles_warming",
        "eta_seconds": 80.0,
        "last_error": "Candle history is not ready",
    }
    if warmup:
        warmup_payload.update(warmup)
    runtime = SimpleNamespace(
        warmup_status=lambda now=None: dict(warmup_payload),
        readiness={},
        last_tick_wall_time=time.time(),
        last_tick_time=time.time(),
        trigger=SimpleNamespace(
            last_rejection={"gate": "feature_snapshot_unavailable", "reason": "Candle history is not ready"}
        ),
        state=SimpleNamespace(event_funnel={}, pipeline={}, last_trade_block_reason=None),
    )
    return SimpleNamespace(
        plan=SimpleNamespace(symbol=symbol),
        runtime=runtime,
        execution=SimpleNamespace(active_trade=trade),
        counters={"ticks": 120, "signals": 0, "trades": 0, "settlements": 0},
        feed=SimpleNamespace(
            stats={"accepted": 120, "bridge_stale": 0, "bridge_malformed": 0},
            diagnostics=lambda: {"stats": {}, "active_ids": {1473: 120}},
        ),
        stalled=False,
        feed_waiting=False,
        needs_manual_recovery=False,
        reload_attempts=0,
        last_reload_at=None,
        pending_reload_id=None,
        last_reload_ack_ok=None,
        last_reload_ack_at=None,
        last_reload_error=None,
        failed=False,
    )


class OperatorStatusTest(unittest.TestCase):
    def _payload(self, **overrides):
        payload = {
            "run_id": "r1",
            "status": "running",
            "mode": "live",
            "asset": "US2000_N",
            "active_id": 1473,
            "balance": 50.0,
            "payout": 0.86,
            "stake": 5.0,
            "min_payout": 86,
            "ticks": 120,
            "signals": 0,
            "trades": 0,
            "settlements": 0,
            "stale_ticks": 0,
            "active_trade": False,
            "account": {"id": 1178575504, "demo": False},
            "portfolio": {"open_trades": 0, "guard": {"halted": False}},
            "live_day": {"day": "2026-12-14", "trades": 4, "wins": 3, "losses": 1, "draws": 0, "net_pnl": 7.2, "stake": 5.0},
        }
        payload.update(overrides)
        return payload

    def test_warmup_state_shows_progress_and_session_stats(self) -> None:
        lane = _fake_lane()
        stats = SessionStats(run_id="r1", mode="live", started_at=1000.0)
        stats.observe_balance(50.0)
        status = build_operator_status(
            payload=self._payload(
                lane_set_name="otc",
                lane_selection_source="lane_set",
                excluded_lanes=["ETHUSD_OTC"],
            ),
            session_stats=stats,
            lanes=[lane],
            client=None,
            schedules={"US2000_N": None},
            events=[{"t": "2026-12-14T20:00:00Z", "kind": "feed_recovered"}],
            now=1100.0,
        )
        self.assertEqual("warming_up", status["state"])
        self.assertEqual("otc", status["lane_set_name"])
        self.assertEqual("lane_set", status["lane_selection_source"])
        self.assertEqual(["ETHUSD_OTC"], status["excluded_lanes"])
        self.assertEqual("WARMING UP", status["headline"])
        self.assertIn("6/8 candles", status["detail"])
        self.assertIn("5/7 tick-covered", status["detail"])
        self.assertIn("ETA 1m 20s", status["detail"])
        self.assertEqual(6, status["warmup"]["completed_candles"])
        self.assertEqual(8, status["warmup"]["required_candles"])
        self.assertEqual("candles_warming", status["warmup"]["warmup_reason"])
        self.assertEqual("Candle history is not ready", status["rejection"]["reason"])
        self.assertEqual(50.0, status["session"]["starting_balance"])
        self.assertEqual(7.2, status["live_day"]["net_pnl"])
        self.assertEqual(1, len(status["events"]))
        self.assertEqual(1473, int(next(iter(status["lane"]["active_ids"]))))

    def test_ready_and_open_trade_states(self) -> None:
        ready_lane = _fake_lane(
            warmup={
                "completed_candles": 8,
                "covered_candles": 7,
                "snapshot_ready": True,
                "market_ready": True,
                "tick_profiles_ready": True,
                "warmup_reason": "",
                "eta_seconds": 0.0,
            }
        )
        ready_lane.runtime.trigger.last_rejection = {"gate": "no_event", "reason": "No auction event fired"}
        stats = SessionStats(run_id="r1", mode="live", started_at=1000.0)
        status = build_operator_status(
            payload=self._payload(),
            session_stats=stats,
            lanes=[ready_lane],
            now=1100.0,
        )
        self.assertEqual("ready_waiting_event", status["state"])
        self.assertEqual("LIVE READY", status["headline"])
        self.assertIn("No auction event fired", status["detail"])

        trade = SimpleNamespace(
            trade_id="t1",
            mode="live",
            direction="PUT",
            entry_price=2627.45,
            stake=5.0,
            payout=0.86,
            expiry_time=1200.0,
            broker_option_id=14542173454,
            status="open",
        )
        open_lane = _fake_lane(
            warmup=ready_lane.runtime.warmup_status(),
            trade=trade,
        )
        status = build_operator_status(
            payload=self._payload(active_trade=True, portfolio={"open_trades": 1, "guard": {"halted": False}}),
            session_stats=stats,
            lanes=[open_lane],
            now=1150.0,
        )
        self.assertEqual("live_trading", status["state"])
        self.assertIn("expires in 50s", status["detail"])
        self.assertEqual("PUT", status["open_trade"]["direction"])
        self.assertEqual(1, status["session"]["open_trades"])

    def test_manual_recovery_precedence(self) -> None:
        lane = _fake_lane()
        lane.needs_manual_recovery = True
        lane.feed_waiting = True
        status = build_operator_status(
            payload=self._payload(),
            session_stats=SessionStats(run_id="r1", mode="live", started_at=1000.0),
            lanes=[lane],
            now=1100.0,
        )
        self.assertEqual("needs_manual_recovery", status["state"])
        self.assertEqual("MANUAL RECOVERY NEEDED", status["headline"])

    def test_stale_coordinator_halt_message_and_active_event(self) -> None:
        lane = _fake_lane(
            warmup={
                "completed_candles": 8,
                "covered_candles": 7,
                "snapshot_ready": True,
                "market_ready": True,
                "tick_profiles_ready": True,
                "warmup_reason": "",
                "eta_seconds": 0.0,
            }
        )
        guard = {
            "halted": True,
            "halt_reason": "settlement_timeout",
            "halt_scope": "account",
            "halt_source": "coordinator",
            "halted_by_run_id": "old-run",
            "halted_at": 123.0,
        }
        status = build_operator_status(
            payload=self._payload(
                run_id="new-run",
                halted=True,
                halt_reason="settlement_timeout",
                halt_scope="account",
                halt_source="coordinator",
                halt_run_id="old-run",
                halted_at=123.0,
                portfolio={"open_trades": 0, "guard": guard},
            ),
            session_stats=SessionStats(run_id="new-run", mode="live", started_at=1000.0),
            lanes=[lane],
            now=1100.0,
            events=[
                {"t": "2026-12-14T20:00:00Z", "kind": "market_ready"},
                {"t": "2026-12-14T20:00:10Z", "kind": "order_skipped"},
            ],
        )
        self.assertEqual("halted", status["state"])
        self.assertEqual("TRADING HALTED", status["headline"])
        self.assertIn("previous run old-run", status["detail"])
        self.assertIn("settlement_timeout", status["detail"])
        self.assertIn("No new orders will be placed", status["detail"])
        self.assertNotIn("halted the lane", status["detail"].lower())
        self.assertTrue(status["halted"])
        self.assertEqual("settlement_timeout", status["halt_reason"])
        self.assertEqual("account", status["halt_scope"])
        self.assertEqual("coordinator", status["halt_source"])
        self.assertEqual("old-run", status["halt_run_id"])
        self.assertTrue(status["halt_stale_previous_run"])
        self.assertEqual("settlement_timeout", status["blocking"]["reason"])
        last = status["events"][-1]
        self.assertEqual("trading_halted", last["kind"])
        self.assertEqual("settlement_timeout", last["reason"])
        self.assertEqual("account", last["scope"])
        self.assertEqual("coordinator", last["source"])
        self.assertEqual("old-run", last["run_id"])
        self.assertTrue(last["stale_previous_run"])

    def test_current_run_halt_message_is_account_scoped(self) -> None:
        guard = {
            "halted": True,
            "halt_reason": "settlement_timeout",
            "halt_scope": "account",
            "halt_source": "coordinator",
            "halted_by_run_id": "r1",
            "halted_at": 123.0,
        }
        status = build_operator_status(
            payload=self._payload(
                run_id="r1",
                halted=True,
                halt_reason="settlement_timeout",
                halt_scope="account",
                halt_source="coordinator",
                halt_run_id="r1",
                halted_at=123.0,
                portfolio={"open_trades": 0, "guard": guard},
            ),
            session_stats=SessionStats(run_id="r1", mode="live", started_at=1000.0),
            lanes=[_fake_lane()],
            now=1100.0,
            events=[{"t": "2026-12-14T20:01:00Z", "kind": "market_ready"}],
        )
        self.assertEqual("halted", status["state"])
        self.assertIn("Account trading halted by coordinator", status["detail"])
        self.assertIn("No new orders will be placed", status["detail"])
        self.assertNotIn("previous run", status["detail"])
        self.assertFalse(status["halt_stale_previous_run"])
        self.assertEqual("trading_halted", status["events"][-1]["kind"])

    def test_kill_switch_halt_message(self) -> None:
        guard = {
            "halted": True,
            "halt_reason": "kill_switch",
            "halt_scope": "account",
            "halt_source": "kill_switch",
            "halted_by_run_id": "r1",
            "halted_at": 123.0,
        }
        status = build_operator_status(
            payload=self._payload(
                run_id="r1",
                halted=True,
                halt_reason="kill_switch",
                halt_scope="account",
                halt_source="kill_switch",
                halt_run_id="r1",
                halted_at=123.0,
                portfolio={"open_trades": 0, "guard": guard},
            ),
            session_stats=SessionStats(run_id="r1", mode="live", started_at=1000.0),
            lanes=[_fake_lane()],
            now=1100.0,
        )
        self.assertEqual("halted", status["state"])
        self.assertIn("kill switch is active", status["detail"])
        self.assertIn("Remove the kill switch file", status["detail"])


class StatusTransportTest(unittest.IsolatedAsyncioTestCase):
    async def test_publish_status_goes_to_extension_not_frame_sinks(self) -> None:
        bridge = ExtensionBridge()
        sent: list[str] = []
        sinks: list[dict] = []

        class FakeSocket:
            async def send(self, payload: str) -> None:
                sent.append(payload)

        bridge.clients.add(FakeSocket())
        bridge.add_sink(sinks.append)
        count = await bridge.publish_status({"state": "warming_up"})
        self.assertEqual(1, count)
        self.assertEqual(1, len(sent))
        envelope = json.loads(sent[0])
        self.assertEqual("IQ_SYSTEM_STATUS", envelope["source"])
        self.assertEqual("warming_up", envelope["status"]["state"])
        self.assertEqual([], sinks)
        self.assertEqual(0, bridge._seq)

    async def test_ack_history_records_reload_ack(self) -> None:
        bridge = ExtensionBridge()
        bridge._handle(
            json.dumps(
                {
                    "source": "IQ_ACK",
                    "action": "reload_tab",
                    "ok": True,
                    "id": 42,
                }
            ),
            client_id=1,
        )
        ack = bridge.find_ack("reload_tab", request_id=42)
        self.assertIsNotNone(ack)
        self.assertTrue(ack["ok"])
        self.assertIsNone(bridge.find_ack("reload_tab", request_id=99))
        self.assertEqual(42, bridge.last_ack["id"])

    async def test_request_page_reload_remembers_request_id(self) -> None:
        from iqoption_api.client import IQClient

        client = IQClient()
        captured: dict = {}

        async def fake_send_one(message, *, active_id=None, client_id=None):
            captured["message"] = dict(message)
            return 1

        client.bridge.send_one = fake_send_one  # type: ignore[method-assign]
        sent = await client.request_page_reload(active_id=1473)
        self.assertTrue(sent)
        self.assertEqual(captured["message"]["id"], client.last_reload_request_id)


class ReloadAckTest(unittest.IsolatedAsyncioTestCase):
    async def test_ack_marks_reload_verified(self) -> None:
        now = time.time()
        lane = SimpleNamespace(
            plan=SimpleNamespace(symbol="US2000_N"),
            pending_reload_id=77,
            reload_requested_at=now,
            last_reload_ack_ok=None,
            last_reload_ack_at=None,
            last_reload_error=None,
        )
        bridge = ExtensionBridge()
        bridge._handle(
            json.dumps(
                {"source": "IQ_ACK", "action": "reload_tab", "ok": True, "id": 77}
            ),
            client_id=1,
        )
        client = SimpleNamespace(bridge=bridge)
        status = FakeStatus()
        runner._check_reload_acks([lane], client, now=now + 1.0, status=status)
        self.assertIsNone(lane.pending_reload_id)
        self.assertTrue(lane.last_reload_ack_ok)
        self.assertTrue(
            any(kind == "page_reload_ack" for kind, _ in status.events)
        )

    async def test_missing_ack_is_reported(self) -> None:
        now = time.time()
        lane = SimpleNamespace(
            plan=SimpleNamespace(symbol="US2000_N"),
            pending_reload_id=88,
            reload_requested_at=now,
            last_reload_ack_ok=None,
            last_reload_ack_at=None,
            last_reload_error=None,
        )
        client = SimpleNamespace(bridge=ExtensionBridge())
        status = FakeStatus()
        runner._check_reload_acks([lane], client, now=now + 10.0, status=status)
        self.assertIsNone(lane.pending_reload_id)
        self.assertFalse(lane.last_reload_ack_ok)
        self.assertIn("no reload ack", lane.last_reload_error)
        self.assertTrue(
            any(kind == "page_reload_unacked" for kind, _ in status.events)
        )


class HeartbeatPublishTest(unittest.IsolatedAsyncioTestCase):
    async def test_heartbeat_publishes_operator_status(self) -> None:
        from tests.test_shutdown import fake_lane

        settings = SimpleNamespace(
            telemetry=SimpleNamespace(heartbeat_seconds=0.01),
            mode="live",
            asset=SimpleNamespace(symbol="US2000_N", active_id=1473),
            symbols=["US2000_N"],
            execution=SimpleNamespace(stake=5.0, min_payout=86),
        )
        lane = fake_lane("US2000_N", 0.0)
        status = FakeStatus()
        published: list[dict] = []

        class FakeClient:
            bridge = SimpleNamespace(clients=set(), client_last_frame={}, client_status={}, frames=[])

            async def publish_system_status(self, payload):
                published.append(dict(payload))
                return 1

        session = SessionStats(run_id="r1", mode="live", started_at=time.time())
        stop = runner.StopController()
        task = asyncio.create_task(
            runner._heartbeat_loop(
                settings,
                [lane],
                status,
                run_id="r1",
                stop=stop,
                client=FakeClient(),
                session_stats=session,
            )
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(published)
        self.assertEqual(1, published[0]["schema_version"])
        self.assertIn("session", published[0])
        self.assertIn("warmup", published[0])
        self.assertTrue(status.heartbeats)


if __name__ == "__main__":
    unittest.main()
