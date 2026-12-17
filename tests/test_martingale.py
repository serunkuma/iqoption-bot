"""Tests for martingale sizing, persistence, runtime, and CLI."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from engines.contracts import RuntimeState
from engines.execution.blitz import BlitzExecutionEngine
from engines.execution.guard import ExecutionGuard, ExecutionGuardConfig
from engines.execution.live_ledger import LiveDayLedger
from engines.execution.paper import PaperExecutionEngine
from engines.risk.bust import (
    bust_exposure,
    choose_l1_for_bust_target,
    compute_martingale_amounts,
)
from engines.risk.engine import RiskEngine
from engines.risk.stake import (
    FixedStakePolicy,
    MartingaleStakePolicy,
    MartingaleStateStore,
    build_stake_policy,
    martingale_state_key,
    martingale_state_path,
    max_stake_limit,
)
from iqoption_api.models import Balance
from settings import SettingsError, load_settings
from tests.paper_helpers import make_signal, write_settings
from tests.test_execution_blitz import FakeBrokerClient, make_order, make_settlement
from tools import __main__ as hub
from tools.martingale import cli as martingale_cli


def _execution(martingale=None, **overrides):
    payload = {
        "stake": 1.0,
        "payout": 0.86,
        "martingale": martingale
        if martingale is not None
        else {
            "enabled": True,
            "payout_rate": 0.86,
            "max_level": 3,
            "amounts": {"level_1": 1.0, "level_2": 3.0, "level_3": 6.0},
            "on_bust": "halt",
        },
    }
    payload.update(overrides)
    return payload


class MartingaleMathTest(unittest.TestCase):
    def test_default_86_payout_three_levels(self) -> None:
        amounts = compute_martingale_amounts(1.0)
        self.assertEqual(
            {"level_1": 1.0, "level_2": 3.0, "level_3": 6.0}, amounts
        )
        self.assertAlmostEqual(10.0, bust_exposure(amounts))

    def test_five_levels_at_86(self) -> None:
        amounts = compute_martingale_amounts(1.0, 0.86, levels=5)
        self.assertEqual(
            {
                "level_1": 1.0,
                "level_2": 3.0,
                "level_3": 6.0,
                "level_4": 13.0,
                "level_5": 28.0,
            },
            amounts,
        )
        self.assertAlmostEqual(51.0, bust_exposure(amounts))
        cumulative = 0.0
        for level in range(1, 6):
            stake = amounts[f"level_{level}"]
            net = stake * 0.86 - cumulative
            self.assertGreaterEqual(net, 0.86 - 1e-9)
            cumulative += stake

    def test_cent_rounding(self) -> None:
        amounts = compute_martingale_amounts(1.0, 0.86, levels=3, rounding="cent")
        self.assertEqual(
            {"level_1": 1.0, "level_2": 2.17, "level_3": 4.69}, amounts
        )
        self.assertAlmostEqual(7.86, bust_exposure(amounts), places=6)

    def test_higher_levels_are_finite_and_increasing(self) -> None:
        amounts = compute_martingale_amounts(1.0, 0.86, levels=10)
        values = [amounts[f"level_{level}"] for level in range(1, 11)]
        self.assertEqual(10, len(values))
        self.assertTrue(all(a < b for a, b in zip(values, values[1:])))
        self.assertTrue(all(value > 0 for value in values))
        self.assertGreater(bust_exposure(amounts), bust_exposure(
            compute_martingale_amounts(1.0, 0.86, levels=3)
        ))

    def test_choose_l1_uses_depth(self) -> None:
        self.assertEqual(1.0, choose_l1_for_bust_target(10.0, 0.86))
        with self.assertRaises(ValueError):
            choose_l1_for_bust_target(0.0, 0.86)

    def test_invalid_math_inputs(self) -> None:
        for kwargs in (
            {"base": 0},
            {"base": 1, "payout": 0},
            {"base": 1, "levels": 0},
            {"base": 1, "rounding": "nope"},
        ):
            with self.assertRaises(ValueError):
                compute_martingale_amounts(**kwargs)


class MartingaleSettingsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_default_is_disabled(self) -> None:
        settings = write_settings(self.root)
        self.assertFalse(settings.execution.martingale.enabled)
        self.assertEqual(3, settings.execution.martingale.max_level)
        self.assertEqual("reset", settings.execution.martingale.on_bust)
        self.assertEqual("lane", settings.execution.martingale.halt_scope)
        self.assertEqual("lane", settings.execution.martingale.scope)
        self.assertEqual((), settings.execution.martingale.amounts)
        self.assertEqual(1.0, settings.execution.stake)
        self.assertEqual(1.0, max_stake_limit(settings))

    def test_five_level_enabled_config_loads(self) -> None:
        amounts = compute_martingale_amounts(1.0, 0.86, levels=5)
        settings = write_settings(
            self.root,
            execution={
                "stake": 1.0,
                "martingale": {
                    "enabled": True,
                    "payout_rate": 0.86,
                    "max_level": 5,
                    "amounts": amounts,
                    "on_bust": "halt",
                },
            },
        )
        self.assertTrue(settings.execution.martingale.enabled)
        self.assertEqual(5, settings.execution.martingale.max_level)
        self.assertEqual("halt", settings.execution.martingale.on_bust)
        self.assertEqual("lane", settings.execution.martingale.halt_scope)
        self.assertEqual(28.0, settings.execution.martingale.amounts[-1])
        self.assertEqual(28.0, max_stake_limit(settings))
        json.dumps(settings.to_dict())

    def test_invalid_martingale_configs_rejected(self) -> None:
        bad_blocks = [
            {"enabled": True},
            {
                "enabled": True,
                "max_level": 3,
                "amounts": {"level_1": 1.0, "level_2": 3.0},
            },
            {
                "enabled": True,
                "max_level": 3,
                "amounts": {"level_1": 1.0, "level_2": 2.0, "level_3": 2.0},
            },
            {
                "enabled": True,
                "max_level": 3,
                "amounts": {"level_1": 2.0, "level_2": 5.0, "level_3": 11.0},
            },
            {
                "enabled": True,
                "payout_rate": 0.87,
                "max_level": 3,
                "amounts": {"level_1": 1.0, "level_2": 3.0, "level_3": 6.0},
            },
            {
                "enabled": True,
                "max_level": 3,
                "amounts": {"level_1": 1.0, "level_2": 3.0, "level_3": 6.0},
                "on_bust": "continue",
            },
            {
                "enabled": True,
                "max_level": 3,
                "amounts": {"level_1": 1.0, "level_2": 3.0, "level_3": 6.0},
                "halt_scope": "everyone",
            },
            {
                "enabled": False,
                "max_level": 0,
                "amounts": {},
            },
            {
                "enabled": True,
                "max_level": 3,
                "amounts": {"level_1": 1.0, "level_2": 3.0, "level_3": 6.0},
                "extra": True,
            },
            {
                "enabled": True,
                "scope": "global",
                "max_level": 3,
                "amounts": {"level_1": 1.0, "level_2": 3.0, "level_3": 6.0},
            },
        ]
        for block in bad_blocks:
            with self.subTest(block=block):
                with self.assertRaises(SettingsError):
                    write_settings(
                        self.root,
                        execution={"stake": 1.0, "martingale": block},
                    )

    def test_account_stake_mismatch_rejected_when_enabled(self) -> None:
        with self.assertRaises(SettingsError):
            write_settings(
                self.root,
                execution={
                    "stake": 2.0,
                    "martingale": {
                        "enabled": True,
                        "payout_rate": 0.86,
                        "max_level": 3,
                        "amounts": {
                            "level_1": 1.0,
                            "level_2": 3.0,
                            "level_3": 6.0,
                        },
                    },
                },
            )


class MartingalePolicyTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = MartingaleStateStore(self.root / "state.json")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _policy(
        self, *, max_level=3, on_bust="halt", halt_scope="lane", key="k"
    ) -> MartingaleStakePolicy:
        amounts = compute_martingale_amounts(1.0, 0.86, levels=max_level)
        return MartingaleStakePolicy(
            amounts=[amounts[f"level_{i}"] for i in range(1, max_level + 1)],
            max_level=max_level,
            payout_rate=0.86,
            on_bust=on_bust,
            halt_scope=halt_scope,
            store=self.store,
            state_key=key,
        )

    def test_sequence_advances_to_max_and_halts(self) -> None:
        policy = self._policy(max_level=5, on_bust="halt")
        self.assertEqual(1, policy.current_level)
        stakes = [policy.current_amount()]
        for _ in range(4):
            self.assertEqual("level_up", policy.on_settlement("loss"))
            stakes.append(policy.current_amount())
        self.assertEqual([1.0, 3.0, 6.0, 13.0, 28.0], stakes)
        self.assertEqual(5, policy.current_level)
        self.assertEqual("bust_halt", policy.on_settlement("loss"))
        self.assertEqual(1, policy.current_level)
        self.assertEqual(1, policy.busts)
        self.assertEqual("bust", policy.last_outcome)
        self.assertTrue(policy.halted)
        self.assertEqual("martingale_bust_halted", policy.halt_reason)
        self.assertEqual("lane", policy.halt_scope)

    def test_default_on_bust_is_reset(self) -> None:
        amounts = compute_martingale_amounts(1.0, 0.86, levels=3)
        policy = MartingaleStakePolicy(
            amounts=[amounts[f"level_{i}"] for i in range(1, 4)],
            max_level=3,
            store=self.store,
            state_key="reset-lane",
        )
        self.assertEqual("reset", policy.on_bust)
        self.assertEqual("lane", policy.halt_scope)
        policy.on_settlement("loss")
        policy.on_settlement("loss")
        self.assertEqual("bust_reset", policy.on_settlement("loss"))
        self.assertEqual(1, policy.current_level)
        self.assertFalse(policy.halted)
        self.assertEqual(1, policy.busts)
        self.assertEqual(1.0, policy.current_amount())

    def test_account_halt_scope_persists(self) -> None:
        policy = self._policy(max_level=3, on_bust="halt", halt_scope="account", key="acct")
        policy.on_settlement("loss")
        policy.on_settlement("loss")
        self.assertEqual("bust_halt", policy.on_settlement("loss"))
        self.assertEqual("martingale_bust", policy.halt_reason)
        restored = self._policy(
            max_level=3, on_bust="halt", halt_scope="lane", key="acct"
        )
        self.assertTrue(restored.halted)
        self.assertEqual("account", restored.halt_scope)
        self.assertEqual("martingale_bust", restored.halt_reason)
        restored.reset()
        self.assertFalse(restored.halted)
        self.assertEqual(1, restored.current_level)

    def test_win_resets_and_draw_stays_on_level(self) -> None:
        policy = self._policy()
        policy.on_settlement("loss")
        self.assertEqual(2, policy.current_level)
        self.assertEqual("win", policy.on_settlement("win"))
        self.assertEqual(1, policy.current_level)
        policy.on_settlement("loss")
        policy.on_settlement("loss")
        self.assertEqual(3, policy.current_level)
        self.assertEqual("draw", policy.on_settlement("draw"))
        self.assertEqual(3, policy.current_level)
        self.assertEqual(2, policy.consecutive_losses)
        self.assertEqual("draw", policy.last_outcome)
        self.assertEqual("bust_halt", policy.on_settlement("loss"))
        self.assertEqual(1, policy.current_level)
        self.assertEqual("unchanged", policy.on_settlement("unknown"))
        self.assertEqual(1, policy.current_level)

    def test_state_persists_across_instances(self) -> None:
        first = self._policy(max_level=5, key="lane")
        first.on_settlement("loss")
        first.on_settlement("loss")
        self.assertEqual(3, first.current_level)
        second = self._policy(max_level=5, key="lane")
        self.assertEqual(3, second.current_level)
        self.assertEqual(6.0, second.current_amount())
        second.on_settlement("win")
        third = self._policy(max_level=5, key="lane")
        self.assertEqual(1, third.current_level)

    def test_persisted_level_above_new_max_fails_closed(self) -> None:
        policy = self._policy(max_level=5, key="lane")
        policy.on_settlement("loss")
        policy.on_settlement("loss")
        policy.on_settlement("loss")
        self.assertEqual(4, policy.current_level)
        with self.assertRaisesRegex(ValueError, "martingale reset"):
            self._policy(max_level=3, key="lane")

    def test_fixed_policy_snapshot(self) -> None:
        fixed = FixedStakePolicy(1.0)
        self.assertEqual(1, fixed.current_level)
        self.assertEqual(1.0, fixed.current_amount())
        self.assertEqual("unchanged", fixed.on_settlement("loss"))
        self.assertFalse(fixed.snapshot()["enabled"])
        self.assertEqual(1.0, fixed.snapshot()["current_stake"])

    def test_settings_state_path_and_key(self) -> None:
        settings = write_settings(
            self.root,
            mode="demo",
            payout=None,
            execution=_execution(),
        )
        path = martingale_state_path(settings)
        self.assertEqual(self.root / "data" / "trade" / "martingale-state.json", path)
        key = martingale_state_key(settings, "BTCUSD_otc")
        self.assertEqual("demo:test:BTCUSD_otc", key)
        policy = build_stake_policy(settings, asset="BTCUSD_otc")
        self.assertTrue(policy.snapshot()["enabled"])
        self.assertEqual("lane", policy.scope)

    def test_account_scope_state_key_and_shared_risk_engine(self) -> None:
        amounts = compute_martingale_amounts(3.0, 0.86, levels=4)
        settings = write_settings(
            self.root,
            mode="demo",
            payout=None,
            execution=_execution(
                {
                    "enabled": True,
                    "scope": "account",
                    "payout_rate": 0.86,
                    "max_level": 4,
                    "amounts": amounts,
                    "on_bust": "reset",
                },
                stake=3.0,
            ),
        )
        self.assertEqual("account", settings.execution.martingale.scope)
        self.assertEqual(33.0, max_stake_limit(settings))
        self.assertEqual(
            "demo:test:ACCOUNT", martingale_state_key(settings, "BTCUSD_otc")
        )
        self.assertEqual(
            martingale_state_key(settings, "BTCUSD_otc"),
            martingale_state_key(settings, "XAUUSD_op"),
        )
        shared = build_stake_policy(settings, asset="BTCUSD_otc")
        self.assertEqual("account", shared.scope)
        self.assertEqual("demo:test:ACCOUNT", shared.state_key)
        first = RiskEngine(settings, asset="BTCUSD_otc", stake_policy=shared)
        second = RiskEngine(settings, asset="XAUUSD_op", stake_policy=shared)
        self.assertEqual(3.0, first.current_amount())
        self.assertEqual("level_up", first.on_settlement("loss"))
        self.assertEqual(2, first.current_level)
        self.assertEqual(7.0, second.current_amount())
        self.assertEqual(2, second.current_level)
        self.assertEqual("level_up", second.on_settlement("loss"))
        self.assertEqual(15.0, first.current_amount())
        self.assertEqual(3, first.current_level)
        self.assertEqual("win", second.on_settlement("win"))
        self.assertEqual(3.0, first.current_amount())
        self.assertEqual(1, first.current_level)
        self.assertEqual(1, second.current_level)


class MartingaleExecutionTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def test_paper_ladder_and_bust_halt(self) -> None:
        settings = write_settings(
            self.root,
            mode="paper",
            payout=0.86,
            execution=_execution(),
        )
        state = RuntimeState(
            asset="BTCUSD_otc", is_running=True, run_id="r", run_source="paper"
        )
        engine = PaperExecutionEngine(settings, state, run_id="r")
        signal = make_signal(signal_expires_at=1000.0)

        trade = await engine.on_signal(signal, 50.0, 100.0)
        assert trade is not None
        self.assertEqual(1.0, trade.stake)
        self.assertEqual(1, trade.martingale_level)
        await engine.on_tick(110.0, 99.0)  # CALL loss
        self.assertEqual(2, state.martingale_level)

        trade = await engine.on_signal(signal, 111.0, 100.0)
        assert trade is not None
        self.assertEqual(3.0, trade.stake)
        self.assertEqual(2, trade.martingale_level)
        await engine.on_tick(171.0, 99.0)  # CALL loss

        trade = await engine.on_signal(signal, 172.0, 100.0)
        assert trade is not None
        self.assertEqual(6.0, trade.stake)
        self.assertEqual(3, trade.martingale_level)
        settlement = await engine.on_tick(232.0, 99.0)  # third loss -> bust halt
        assert settlement is not None
        self.assertEqual("loss", settlement.trade.outcome)
        self.assertFalse(engine.portfolio.guard.halted)
        self.assertTrue(state.trading_halted)
        self.assertEqual("martingale_bust_halted", state.halt_reason)
        self.assertEqual(1, state.martingale_level)
        self.assertIsNone(await engine.on_signal(signal, 240.0, 100.0))

    async def test_paper_win_resets_and_state_survives_restart(self) -> None:
        settings = write_settings(
            self.root,
            mode="paper",
            payout=0.86,
            execution=_execution(),
        )
        state = RuntimeState(
            asset="BTCUSD_otc", is_running=True, run_id="r1", run_source="paper"
        )
        engine = PaperExecutionEngine(settings, state, run_id="r1")
        signal = make_signal(signal_expires_at=1000.0)
        await engine.on_signal(signal, 50.0, 100.0)
        await engine.on_tick(110.0, 99.0)  # loss -> level 2 persisted
        self.assertEqual(2, state.martingale_level)

        state2 = RuntimeState(
            asset="BTCUSD_otc", is_running=True, run_id="r2", run_source="paper"
        )
        engine2 = PaperExecutionEngine(settings, state2, run_id="r2")
        self.assertEqual(2, state2.martingale_level)
        trade = await engine2.on_signal(signal, 120.0, 100.0)
        assert trade is not None
        self.assertEqual(3.0, trade.stake)
        await engine2.on_tick(180.0, 101.0)  # win -> reset
        self.assertEqual(1, state2.martingale_level)
        trade = await engine2.on_signal(signal, 190.0, 100.0)
        assert trade is not None
        self.assertEqual(1.0, trade.stake)

    async def test_blitz_uses_ladder_stakes_and_max_stake_guard(self) -> None:
        settings = write_settings(
            self.root,
            mode="demo",
            payout=None,
            execution=_execution(),
        )
        class StakeEchoClient(FakeBrokerClient):
            async def buy(self, **kwargs):
                self.buy_calls.append(dict(kwargs))
                order = make_order()
                from iqoption_api.models import Order

                return Order(
                    option_id=order.option_id,
                    active_id=order.active_id,
                    direction=order.direction,
                    stake=float(kwargs["stake"]),
                    open_price=order.open_price,
                    expiry=order.expiry,
                    created=order.created,
                    expiration_size=order.expiration_size,
                    payout_percent=order.payout_percent,
                    request_id=order.request_id,
                    raw=order.raw,
                )

        client = StakeEchoClient(
            order=make_order(), settlement=make_settlement(result="loose")
        )
        client.balance_value = Balance(id=108121381, amount=10.0, currency="USD", type=4)
        state = RuntimeState(
            asset="BTCUSD_otc", is_running=True, run_id="demo", run_source="paper"
        )
        engine = BlitzExecutionEngine(
            settings,
            client,
            state,
            active_id=2148,
            run_id="demo",
            demo=True,
            balance_id=108121381,
        )
        await engine.start()
        signal = make_signal(signal_expires_at=10_000_000_000.0)
        tick_base = time.time() + 1.0
        for index, (expected_stake, level) in enumerate(
            ((1.0, 1), (3.0, 2), (6.0, 3))
        ):
            trade = await engine.on_signal(signal, tick_base + index * 100.0, 100.0)
            assert trade is not None
            self.assertEqual(expected_stake, trade.stake)
            self.assertEqual(level, trade.martingale_level)
            await engine._settle_task
            settlement = await engine.on_tick(160.0, 99.0)
            self.assertIsNotNone(settlement)
        self.assertEqual([1.0, 3.0, 6.0], [call["stake"] for call in client.buy_calls])
        self.assertFalse(engine.guard.halted)
        self.assertTrue(state.trading_halted)
        self.assertEqual("martingale_bust_halted", state.halt_reason)
        self.assertEqual(1, state.martingale_level)

    async def test_paper_account_scope_shared_across_lanes(self) -> None:
        amounts = compute_martingale_amounts(3.0, 0.86, levels=4)
        settings = write_settings(
            self.root,
            mode="paper",
            payout=0.86,
            execution=_execution(
                {
                    "enabled": True,
                    "scope": "account",
                    "payout_rate": 0.86,
                    "max_level": 4,
                    "amounts": amounts,
                },
                stake=3.0,
            ),
        )
        shared = build_stake_policy(settings)
        state_a = RuntimeState(
            asset="BTCUSD_otc", is_running=True, run_id="a", run_source="paper"
        )
        state_b = RuntimeState(
            asset="XAUUSD_op", is_running=True, run_id="b", run_source="paper"
        )
        engine_a = PaperExecutionEngine(
            settings, state_a, run_id="a", stake_policy=shared
        )
        engine_b = PaperExecutionEngine(
            settings, state_b, run_id="b", stake_policy=shared
        )
        signal = make_signal(signal_expires_at=10000.0)
        trade_a = await engine_a.on_signal(signal, 50.0, 100.0)
        assert trade_a is not None
        self.assertEqual(3.0, trade_a.stake)
        self.assertEqual(1, trade_a.martingale_level)
        await engine_a.on_tick(110.0, 99.0)  # loss on lane A -> account level 2
        self.assertEqual(2, shared.current_level)

        trade_b = await engine_b.on_signal(signal, 120.0, 100.0)
        assert trade_b is not None
        self.assertEqual(7.0, trade_b.stake)
        self.assertEqual(2, trade_b.martingale_level)
        await engine_b.on_tick(180.0, 99.0)  # loss on lane B -> account level 3
        self.assertEqual(3, shared.current_level)

        trade_a2 = await engine_a.on_signal(signal, 190.0, 100.0)
        assert trade_a2 is not None
        self.assertEqual(15.0, trade_a2.stake)
        self.assertEqual(3, trade_a2.martingale_level)
        await engine_a.on_tick(250.0, 101.0)  # win on lane A resets account
        self.assertEqual(1, shared.current_level)
        trade_b2 = await engine_b.on_signal(signal, 260.0, 100.0)
        assert trade_b2 is not None
        self.assertEqual(3.0, trade_b2.stake)

    async def test_paper_default_bust_resets_and_keeps_trading(self) -> None:
        amounts = compute_martingale_amounts(1.0, 0.86, levels=3)
        settings = write_settings(
            self.root,
            mode="paper",
            payout=0.86,
            execution=_execution(
                {
                    "enabled": True,
                    "payout_rate": 0.86,
                    "max_level": 3,
                    "amounts": amounts,
                }
            ),
        )
        state = RuntimeState(
            asset="BTCUSD_otc", is_running=True, run_id="r", run_source="paper"
        )
        engine = PaperExecutionEngine(settings, state, run_id="r")
        signal = make_signal(signal_expires_at=10000.0)
        for index in range(3):
            trade = await engine.on_signal(signal, 50.0 + index * 100.0, 100.0)
            assert trade is not None
            self.assertEqual((1.0, 3.0, 6.0)[index], trade.stake)
            await engine.on_tick(110.0 + index * 100.0, 99.0)
        self.assertEqual(1, state.martingale_level)
        self.assertFalse(state.trading_halted)
        self.assertFalse(engine.portfolio.guard.halted)
        trade = await engine.on_signal(signal, 400.0, 100.0)
        assert trade is not None
        self.assertEqual(1.0, trade.stake)

    async def test_paper_account_halt_scope_stops_shared_guard(self) -> None:
        amounts = compute_martingale_amounts(1.0, 0.86, levels=2)
        settings = write_settings(
            self.root,
            mode="paper",
            payout=0.86,
            execution=_execution(
                {
                    "enabled": True,
                    "payout_rate": 0.86,
                    "max_level": 2,
                    "amounts": amounts,
                    "on_bust": "halt",
                    "halt_scope": "account",
                }
            ),
        )
        state = RuntimeState(
            asset="BTCUSD_otc", is_running=True, run_id="r", run_source="paper"
        )
        engine = PaperExecutionEngine(settings, state, run_id="r")
        signal = make_signal(signal_expires_at=10000.0)
        await engine.on_signal(signal, 50.0, 100.0)
        await engine.on_tick(110.0, 99.0)
        await engine.on_signal(signal, 111.0, 100.0)
        await engine.on_tick(171.0, 99.0)
        self.assertTrue(engine.portfolio.guard.halted)
        self.assertEqual("martingale_bust", state.halt_reason)
        self.assertTrue(state.trading_halted)
        self.assertIsNone(await engine.on_signal(signal, 200.0, 100.0))

    async def test_blitz_balance_check_uses_current_rung(self) -> None:
        settings = write_settings(
            self.root,
            mode="demo",
            payout=None,
            execution=_execution(),
        )
        # Persist level 2 so the required start stake is $3.
        key = martingale_state_key(settings, "BTCUSD_otc")
        MartingaleStateStore(martingale_state_path(settings)).save(
            key,
            {"level": 2, "consecutive_losses": 1, "max_level": 3, "busts": 0},
        )
        client = FakeBrokerClient(order=make_order(), settlement=make_settlement())
        client.balance_value = Balance(id=108121381, amount=2.0, currency="USD", type=4)
        state = RuntimeState(
            asset="BTCUSD_otc", is_running=True, run_id="demo", run_source="paper"
        )
        engine = BlitzExecutionEngine(
            settings,
            client,
            state,
            active_id=2148,
            run_id="demo",
            demo=True,
            balance_id=108121381,
        )
        with self.assertRaises(Exception):
            await engine.start()

    def test_guard_refuses_balance_below_current_stake(self) -> None:
        guard = ExecutionGuard(ExecutionGuardConfig(min_balance=1.0))
        decision = guard.check(
            now=1.0,
            stake=3.0,
            payout_percent=86,
            has_open_trade=False,
            balance=2.0,
            demo=True,
        )
        self.assertFalse(decision.allowed)
        self.assertEqual("balance_below_stake", decision.reason)

    def test_runner_client_uses_max_ladder_stake(self) -> None:
        import runner
        from engines.market.assets import AssetRegistry

        settings = write_settings(
            self.root,
            mode="demo",
            payout=None,
            execution=_execution(),
        )
        repo_root = Path(__file__).resolve().parents[1]
        client = runner._build_client(
            settings,
            AssetRegistry.load(runner.default_registry_path(repo_root)),
        )
        self.assertEqual(6.0, client.limits.max_stake)


class MartingaleCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.settings = write_settings(
            self.root,
            mode="live",
            payout=None,
            execution={
                "stake": 1.0,
                "demo_only": False,
                "live_balance_id": 900000001,
                "min_payout": 86,
            },
        )
        self.settings_path = self.root / "settings.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, argv):
        out = io.StringIO()
        err = io.StringIO()
        with mock.patch.object(martingale_cli, "ROOT", self.root):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = martingale_cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_calc_default_and_max_level(self) -> None:
        code, out, _ = self._run(["calc", "--stake", "1"])
        self.assertEqual(0, code)
        self.assertIn("Full bust exposure  : $10.00", out)
        code, out, _ = self._run(
            ["calc", "--stake", "1", "--max-level", "5", "--json"]
        )
        self.assertEqual(0, code)
        payload = json.loads(out)
        self.assertEqual(5, payload["max_level"])
        self.assertEqual(28.0, payload["amounts"]["level_5"])
        self.assertEqual(51.0, payload["full_bust_exposure"])

    def test_calc_balance_budget_and_cent_rounding_json(self) -> None:
        code, out, err = self._run(
            [
                "calc",
                "--balance",
                "8.06",
                "--busts",
                "10",
                "--rounding",
                "cent",
                "--json",
            ]
        )
        self.assertEqual(0, code)
        payload = json.loads(out)
        self.assertEqual("cent", payload["rounding"])
        self.assertEqual(7.86, payload["full_bust_exposure"])
        self.assertTrue(payload["full_exposure_covered"])
        # Derived-base message must not corrupt JSON.
        self.assertIn("Derived base stake", err)

    def test_set_enable_five_levels_and_disable(self) -> None:
        code, out, _ = self._run(
            [
                "set",
                "test",
                "--stake",
                "1",
                "--max-level",
                "5",
                "--enable",
            ]
        )
        self.assertEqual(0, code)
        raw = json.loads(self.settings_path.read_text(encoding="utf-8"))
        martingale = raw["accounts"]["test"]["martingale"]
        self.assertTrue(martingale["enabled"])
        self.assertEqual(5, martingale["max_level"])
        self.assertEqual(28.0, martingale["amounts"]["level_5"])
        self.assertEqual(0.86, martingale["payout_rate"])
        self.assertEqual("reset", martingale["on_bust"])
        self.assertEqual("lane", martingale["halt_scope"])
        backups = list((self.root / "data" / "backups" / "settings").glob("*.bak.*"))
        self.assertEqual(1, len(backups))

        code, out, _ = self._run(["set", "test", "--disable"])
        self.assertEqual(0, code)
        raw = json.loads(self.settings_path.read_text(encoding="utf-8"))
        self.assertFalse(raw["accounts"]["test"]["martingale"]["enabled"])
        self.assertEqual(5, raw["accounts"]["test"]["martingale"]["max_level"])

    def test_set_on_bust_halt_scope(self) -> None:
        code, _, _ = self._run(
            [
                "set",
                "test",
                "--stake",
                "1",
                "--on-bust",
                "halt",
                "--halt-scope",
                "account",
                "--enable",
            ]
        )
        self.assertEqual(0, code)
        raw = json.loads(self.settings_path.read_text(encoding="utf-8"))
        martingale = raw["accounts"]["test"]["martingale"]
        self.assertEqual("halt", martingale["on_bust"])
        self.assertEqual("account", martingale["halt_scope"])

    def test_set_dry_run_does_not_write(self) -> None:
        before = self.settings_path.read_text(encoding="utf-8")
        code, out, _ = self._run(
            [
                "set",
                "test",
                "--stake",
                "1",
                "--max-level",
                "4",
                "--enable",
                "--dry-run",
            ]
        )
        self.assertEqual(0, code)
        self.assertIn("DRY RUN", out)
        self.assertEqual(before, self.settings_path.read_text(encoding="utf-8"))

    def test_set_rejects_payout_above_floor(self) -> None:
        code, _, err = self._run(
            [
                "set",
                "test",
                "--stake",
                "1",
                "--payout",
                "0.87",
                "--enable",
            ]
        )
        self.assertEqual(2, code)
        self.assertIn("above the resolved payout floor", err)

    def test_set_account_scope_disables_dynamic_stake(self) -> None:
        raw = json.loads(self.settings_path.read_text(encoding="utf-8"))
        raw["accounts"]["test"]["stake_mode"] = "dynamic"
        raw["accounts"]["test"]["dynamic_stake"] = {
            "enabled": True,
            "max_multiplier": 2.0,
            "max_stake": 10.0,
            "max_stake_pct_balance": 0.0,
            "stake_step": 0.01,
        }
        self.settings_path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
        code, out, err = self._run(
            [
                "set",
                "test",
                "--stake",
                "3",
                "--max-level",
                "4",
                "--scope",
                "account",
                "--enable",
                "--json",
            ]
        )
        self.assertEqual(0, code, err)
        updated = json.loads(self.settings_path.read_text(encoding="utf-8"))
        account = updated["accounts"]["test"]
        self.assertEqual("martingale", account["stake_mode"])
        self.assertEqual(3.0, account["stake"])
        self.assertFalse(account["dynamic_stake"]["enabled"])
        martingale = account["martingale"]
        self.assertTrue(martingale["enabled"])
        self.assertEqual("account", martingale["scope"])
        self.assertEqual(4, martingale["max_level"])
        self.assertEqual(
            {"level_1": 3.0, "level_2": 7.0, "level_3": 15.0, "level_4": 33.0},
            martingale["amounts"],
        )
        payload = json.loads(out)
        self.assertEqual("account", payload["scope"])

    def test_show_account_scope_state_and_reset(self) -> None:
        code, _, _ = self._run(
            [
                "set",
                "test",
                "--stake",
                "3",
                "--max-level",
                "4",
                "--scope",
                "account",
                "--enable",
            ]
        )
        self.assertEqual(0, code)
        settings = load_settings(self.settings_path, repo_root=self.root)
        key = martingale_state_key(settings, "BTCUSD_otc")
        self.assertEqual("live:test:ACCOUNT", key)
        MartingaleStateStore(martingale_state_path(settings)).save(
            key,
            {"level": 2, "consecutive_losses": 1, "max_level": 4, "busts": 0},
        )
        code, out, _ = self._run(["show", "test", "--json"])
        self.assertEqual(0, code)
        payload = json.loads(out)
        self.assertEqual("account", payload["scope"])
        self.assertIn(key, payload["states"])
        code, out, _ = self._run(["reset", "test", "--asset", "XAUUSD_op", "--json"])
        self.assertEqual(0, code)
        self.assertEqual([key], json.loads(out)["reset"])

    def test_runner_builds_shared_policy_only_for_account_scope(self) -> None:
        import runner

        lane_settings = write_settings(
            self.root,
            mode="live",
            payout=None,
            execution={
                "stake": 3.0,
                "demo_only": False,
                "live_balance_id": 900000001,
                "martingale": {
                    "enabled": True,
                    "scope": "lane",
                    "max_level": 2,
                    "amounts": {"level_1": 3.0, "level_2": 7.0},
                },
            },
        )
        self.assertIsNone(runner._account_stake_policy(lane_settings))
        code, _, _ = self._run(
            ["set", "test", "--stake", "3", "--max-level", "2", "--scope", "account", "--enable"]
        )
        self.assertEqual(0, code)
        account_settings = load_settings(self.settings_path, repo_root=self.root)
        shared = runner._account_stake_policy(account_settings)
        self.assertIsNotNone(shared)
        assert shared is not None
        self.assertEqual("account", shared.scope)
        self.assertEqual("live:test:ACCOUNT", shared.state_key)

    def test_show_and_reset_state(self) -> None:
        code, out, _ = self._run(
            ["set", "test", "--stake", "1", "--max-level", "4", "--enable"]
        )
        self.assertEqual(0, code)
        settings = load_settings(self.settings_path, repo_root=self.root)
        key = martingale_state_key(settings, "BTCUSD_otc")
        MartingaleStateStore(martingale_state_path(settings)).save(
            key,
            {"level": 2, "consecutive_losses": 1, "max_level": 4, "busts": 0},
        )
        code, out, _ = self._run(["show", "test", "--json"])
        self.assertEqual(0, code)
        payload = json.loads(out)
        self.assertTrue(payload["enabled"])
        self.assertEqual(4, payload["max_level"])
        self.assertIn(key, payload["states"])
        code, out, _ = self._run(
            ["reset", "test", "--asset", "BTCUSD_otc", "--json"]
        )
        self.assertEqual(0, code)
        payload = json.loads(out)
        self.assertEqual([key], payload["reset"])

    def test_tool_hub_registration(self) -> None:
        self.assertIn("martingale", hub.COMMANDS)
        self.assertIn("martingale", hub.usage())


if __name__ == "__main__":
    unittest.main()
