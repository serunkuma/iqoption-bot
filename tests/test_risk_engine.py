"""Tests for the shared risk engine and dynamic conviction-scaled stakes."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path

from engines.contracts import RuntimeState
from engines.execution.blitz import BlitzExecutionEngine
from engines.execution.paper import PaperExecutionEngine
from engines.risk.engine import RiskEngine
from settings import SettingsError, load_settings
from tests.paper_helpers import make_signal, write_settings
from tests.test_execution_blitz import FakeBrokerClient, make_order, make_settlement


def _qualified_decision(
    *,
    status: str = "validated",
    eligible: bool = True,
    decision: str = "pass",
    band_cap: float = 2.0,
    conviction: float = 0.5,
    probability: float = 0.63,
) -> dict:
    return {
        "schema_version": "1.0.0",
        "playbook_id": "pb-e4-rotation-liquidity-sweep-reversal",
        "status": status,
        "confidence": "medium" if status == "validated" else "low",
        "decision": decision,
        "passed": eligible,
        "eligible": eligible,
        "trade_allowed": eligible,
        "policy": {"policy_version": "1", "policy_sha256": "abc"},
        "probability_estimate": probability,
        "probability_source": "scorecard_selection",
        "sizing": {
            "band_id": "edge_high" if eligible else "edge_low",
            "band_cap": band_cap if eligible else 1.0,
            "conviction": conviction if eligible else 0.0,
            "probability_used": probability if eligible else 0.4,
            "probability_source": "manual_scorecard",
            "weighted_axis_score": 0.8,
            "components": {"score_margin": 0.6},
        },
    }


class DynamicStakeSettingsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_dynamic_mode_loads_and_is_exclusive_with_martingale(self) -> None:
        settings = write_settings(
            self.root,
            execution={
                "stake": 1.0,
                "dynamic_stake": {"enabled": True, "max_multiplier": 2.0},
            },
        )
        self.assertTrue(settings.execution.dynamic_stake.enabled)
        self.assertEqual("dynamic", settings.execution.stake_mode)
        with self.assertRaises(SettingsError):
            write_settings(
                self.root,
                execution={
                    "stake": 1.0,
                    "martingale": {
                        "enabled": True,
                        "max_level": 2,
                        "amounts": {"level_1": 1.0, "level_2": 3.0},
                    },
                    "dynamic_stake": {"enabled": True},
                },
            )

    def test_dynamic_rejects_caps_below_base_or_bad_multiplier(self) -> None:
        with self.assertRaises(SettingsError):
            write_settings(
                self.root,
                execution={
                    "stake": 2.0,
                    "dynamic_stake": {"enabled": True, "max_stake": 1.0},
                },
            )
        with self.assertRaises(SettingsError):
            write_settings(
                self.root,
                execution={
                    "stake": 1.0,
                    "dynamic_stake": {"enabled": True, "max_multiplier": 0.5},
                },
            )

    def test_settings_are_frozen_and_policy_snapshot_hash_is_stable(self) -> None:
        settings = write_settings(
            self.root,
            execution={
                "stake": 1.0,
                "dynamic_stake": {"enabled": True, "max_multiplier": 2.0},
            },
        )
        with self.assertRaises(FrozenInstanceError):
            settings.execution.stake = 5.0  # type: ignore[misc]
        engine = RiskEngine(settings, asset="BTCUSD_otc")
        first = engine.policy_hash
        engine.evaluate(make_signal(), playbook_decision=None)
        self.assertEqual(first, engine.policy_hash)
        snapshot = engine.snapshot()
        self.assertEqual("dynamic", snapshot["stake_mode"])
        self.assertEqual(first, snapshot["risk_policy_hash"])


class RiskEngineDynamicTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _engine(self, **dynamic_overrides) -> RiskEngine:
        dynamic = {
            "enabled": True,
            "max_multiplier": 2.0,
            "max_stake": None,
            "max_stake_pct_balance": 0.0,
            "stake_step": 0.01,
        }
        dynamic.update(dynamic_overrides)
        settings = write_settings(
            self.root,
            execution={"stake": 1.0, "payout": 0.86, "dynamic_stake": dynamic},
        )
        return RiskEngine(settings, asset="BTCUSD_otc")

    def test_base_stake_is_the_minimum_and_no_decision_never_amplifies(self) -> None:
        engine = self._engine()
        signal = make_signal()
        missing = engine.evaluate(signal, playbook_decision=None, balance=10.0)
        self.assertTrue(missing.allowed)
        self.assertEqual(1.0, missing.stake)
        self.assertEqual("dynamic_base_only_no_decision", missing.reason)
        below = engine.evaluate(
            signal,
            playbook_decision=_qualified_decision(eligible=False, decision="below_score"),
            balance=10.0,
        )
        self.assertEqual(1.0, below.stake)
        self.assertEqual(1.0, below.multiplier)
        watch = engine.evaluate(
            signal,
            playbook_decision=_qualified_decision(
                status="watch", eligible=False, decision="watch_shadow"
            ),
            balance=10.0,
        )
        self.assertEqual(1.0, watch.stake)
        self.assertEqual(0.0, watch.conviction)

    def test_stake_is_proportional_to_band_cap_and_conviction(self) -> None:
        engine = self._engine()
        signal = make_signal()
        low = engine.evaluate(
            signal,
            playbook_decision=_qualified_decision(conviction=0.0, band_cap=2.0),
            balance=10.0,
        )
        mid = engine.evaluate(
            signal,
            playbook_decision=_qualified_decision(conviction=0.5, band_cap=2.0),
            balance=10.0,
        )
        high = engine.evaluate(
            signal,
            playbook_decision=_qualified_decision(conviction=1.0, band_cap=2.0),
            balance=10.0,
        )
        self.assertEqual(1.0, low.stake)
        self.assertEqual(1.5, mid.stake)
        self.assertEqual(2.0, high.stake)
        self.assertEqual(0.6, mid.components.get("score_margin"))

    def test_caps_from_multiplier_max_stake_balance_and_broker(self) -> None:
        engine = self._engine(max_multiplier=1.8)
        signal = make_signal()
        decision = _qualified_decision(conviction=1.0, band_cap=2.0)
        result = engine.evaluate(signal, playbook_decision=decision, balance=10.0)
        self.assertEqual(1.8, result.stake)
        engine = self._engine(max_stake=1.25)
        result = engine.evaluate(signal, playbook_decision=decision, balance=10.0)
        self.assertEqual(1.25, result.stake)
        self.assertEqual("max_stake", result.cap_applied)
        engine = self._engine(max_stake_pct_balance=0.1)
        result = engine.evaluate(signal, playbook_decision=decision, balance=12.0)
        self.assertEqual(1.2, result.stake)
        self.assertEqual("max_stake_pct_balance", result.cap_applied)
        result = engine.evaluate(
            signal,
            playbook_decision=decision,
            balance=100.0,
            broker_max_stake=1.1,
        )
        self.assertEqual(1.1, result.stake)
        self.assertEqual("broker_max_stake", result.cap_applied)

    def test_balance_below_base_rejects_and_step_rounds_down(self) -> None:
        engine = self._engine(stake_step=0.1)
        signal = make_signal()
        rejected = engine.evaluate(
            signal,
            playbook_decision=_qualified_decision(conviction=1.0),
            balance=0.5,
        )
        self.assertFalse(rejected.allowed)
        self.assertEqual("balance_below_base_stake", rejected.reason)
        rounded = engine.evaluate(
            signal,
            playbook_decision=_qualified_decision(conviction=0.333, band_cap=2.0),
            balance=10.0,
        )
        self.assertEqual(1.3, rounded.stake)

    def test_manual_and_trained_signals_use_same_sizing_path(self) -> None:
        engine = self._engine()
        decision = _qualified_decision(conviction=0.5, band_cap=2.0)
        manual = make_signal(
            setup_type="PUT_MEAN_REVERSION", trade_type="mean_reversion", probability=0.57
        )
        trained = make_signal(
            setup_type="CALL_CONTINUATION", trade_type="continuation", probability=0.71
        )
        a = engine.evaluate(manual, playbook_decision=decision, balance=10.0)
        b = engine.evaluate(trained, playbook_decision=decision, balance=10.0)
        self.assertEqual(a.stake, b.stake)
        self.assertEqual(1.5, a.stake)


class DynamicExecutionTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _settings(self):
        return write_settings(
            self.root,
            mode="paper",
            payout=0.86,
            execution={
                "stake": 1.0,
                "dynamic_stake": {
                    "enabled": True,
                    "max_multiplier": 2.0,
                    "stake_step": 0.01,
                },
            },
        )

    async def test_paper_dynamic_stake_is_journaled_and_does_not_chase_losses(self) -> None:
        settings = self._settings()
        state = RuntimeState(
            asset="BTCUSD_otc", is_running=True, run_id="r", run_source="paper"
        )
        engine = PaperExecutionEngine(settings, state, run_id="r")
        decision = _qualified_decision(conviction=0.5, band_cap=2.0)
        signal = make_signal(
            signal_expires_at=1000.0,
            context_snapshot={"playbook_decision": decision},
        )
        trade = await engine.on_signal(signal, 50.0, 100.0)
        assert trade is not None
        self.assertEqual(1.5, trade.stake)
        self.assertEqual(
            "dynamic",
            trade.signal_context["risk_decision"]["stake_mode"],
        )
        self.assertEqual(1.5, trade.signal_context["risk_decision"]["stake"])
        await engine.on_tick(110.0, 99.0)  # loss
        self.assertEqual(1, state.martingale_level)
        next_trade = await engine.on_signal(signal, 120.0, 100.0)
        assert next_trade is not None
        self.assertEqual(1.5, next_trade.stake)
        self.assertEqual("dynamic", engine.status()["risk_engine"]["stake_mode"])

    async def test_blitz_passes_dynamic_stake_and_journals_risk_decision(self) -> None:
        settings = write_settings(
            self.root,
            mode="demo",
            payout=None,
            active_id=2148,
            engine="cycle_driven",
            execution={
                "stake": 1.0,
                "dynamic_stake": {
                    "enabled": True,
                    "max_multiplier": 2.0,
                    "stake_step": 0.01,
                },
            },
        )
        events: list[tuple[str, dict]] = []
        client = FakeBrokerClient(order=make_order(), settlement=make_settlement())
        state = RuntimeState(
            asset="BTCUSD_otc", is_running=True, run_id="demo-test", run_source="paper"
        )
        engine = BlitzExecutionEngine(
            settings,
            client,
            state,
            active_id=2148,
            run_id="demo-test",
            event_sink=lambda kind, fields: events.append((kind, dict(fields))),
        )
        await engine.start()
        decision = _qualified_decision(conviction=1.0, band_cap=2.0)
        signal = make_signal(
            signal_expires_at=10_000.0,
            context_snapshot={"playbook_decision": decision},
        )
        trade = await engine.on_signal(signal, 100.0, 100.0)
        assert trade is not None
        self.assertEqual(2.0, client.buy_calls[0]["stake"])
        self.assertEqual(2.0, trade.signal_context["risk_decision"]["stake"])
        intent = [fields for kind, fields in events if kind == "order_intent"][0]
        self.assertEqual("dynamic", intent["stake_mode"])
        self.assertEqual(2.0, intent["stake"])
        await engine._settle_task
        settlement = await engine.on_tick(161.0, 101.0)
        assert settlement is not None
        self.assertEqual("win", settlement.trade.outcome)


if __name__ == "__main__":
    unittest.main()
