"""Account-level martingale concurrency: ladder anchor and one-off trades."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from engines.runtime.coordinator import AccountCoordinator
from settings import load_settings
from tests.test_lane_portfolio_daemon import (
    _write_real_settings_copy,
    free_port,
)

ROOT = Path(__file__).resolve().parents[1]


class AccountMartingaleConcurrencyTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.port = free_port()
        self.settings_path = _write_real_settings_copy(
            self.root, port=self.port, account="tournament2"
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _settings(self):
        return load_settings(
            self.settings_path, account="tournament2", repo_root=ROOT
        )

    async def _admit(self, coordinator, symbol, *, run_id="r1", cautious=False, stake=3.0):
        return await coordinator.admit_order(
            run_id=run_id,
            symbol=symbol,
            asset=symbol,
            stake=float(stake),
            direction="CALL",
            mode="live",
            cautious=cautious,
        )

    async def _confirm(self, coordinator, token, symbol, trade_id="t"):
        return await coordinator.confirm_order(
            token,
            symbol=symbol,
            trade_id=trade_id,
            option_id=hash(token) % 1_000_000,
            direction="CALL",
            stake=3.0,
        )

    async def _settle(self, coordinator, token, symbol, outcome, *, profit=0.0, trade_id="t"):
        return await coordinator.settle_order(
            token,
            symbol=symbol,
            trade_id=trade_id,
            option_id=hash(token) % 1_000_000,
            outcome=outcome,
            profit=float(profit),
            stake=3.0,
            at=time.time(),
        )

    async def _seed_ladder_level(self, coordinator, target_level: int) -> None:
        # Build a ladder using sequential single anchor losses.
        for index in range(1, target_level):
            symbol = "US2000_N"
            admit = await self._admit(coordinator, symbol)
            self.assertTrue(admit["allowed"])
            token = admit["token"]
            await self._confirm(coordinator, token, symbol, f"seed-{index}")
            settled = await self._settle(
                coordinator, token, symbol, "loss", profit=-admit["stake"]
            )
            self.assertEqual("level_up", settled["policy_outcome"])

    async def test_anchor_and_concurrent_one_offs(self) -> None:
        coordinator = AccountCoordinator(self._settings())
        self.assertEqual(3, coordinator.max_open_trades)
        self.assertEqual(3, coordinator.max_concurrent_trades)
        # First flat trade is the ladder anchor.
        first = await self._admit(coordinator, "US2000_N")
        self.assertTrue(first["allowed"])
        self.assertEqual("ladder", first["kind"])
        self.assertTrue(first["ladder_eligible"])
        self.assertFalse(first["one_off"])
        self.assertEqual(3.0, first["stake"])
        self.assertEqual(1, first["level"])
        # Concurrent trades become base-stake level-1 one-offs.
        second = await self._admit(coordinator, "XAUUSD_op")
        third = await self._admit(coordinator, "USOUSD_op")
        for row in (second, third):
            self.assertTrue(row["allowed"])
            self.assertEqual("concurrent_one_off", row["kind"])
            self.assertTrue(row["one_off"])
            self.assertFalse(row["ladder_eligible"])
            self.assertEqual(3.0, row["stake"])
            self.assertEqual(1, row["level"])
        # Concurrent cap is 3.
        fourth = await self._admit(coordinator, "AXY")
        self.assertFalse(fourth["allowed"])
        self.assertEqual("account_open_trade", fourth["reason"])

        await self._confirm(coordinator, first["token"], "US2000_N", "ladder-1")
        await self._confirm(coordinator, second["token"], "XAUUSD_op", "oneoff-1")
        # One-off loss never changes the ladder.
        one = await self._settle(
            coordinator,
            second["token"],
            "XAUUSD_op",
            "loss",
            profit=-3.0,
            trade_id="oneoff-1",
        )
        self.assertEqual("ignored_concurrent_one_off", one["ladder_effect"])
        self.assertEqual("unchanged", one["policy_outcome"])
        risk = await coordinator.risk_state("US2000_N")
        self.assertEqual(1, risk["current_level"])
        self.assertEqual(3.0, risk["current_amount"])
        # Anchor loss advances the ladder for the next fresh anchor.
        anchor_loss = await self._settle(
            coordinator,
            first["token"],
            "US2000_N",
            "loss",
            profit=-3.0,
            trade_id="ladder-1",
        )
        self.assertEqual("level_up", anchor_loss["policy_outcome"])
        self.assertEqual(2, anchor_loss["state"]["current_level"])
        self.assertEqual(7.0, anchor_loss["state"]["current_amount"])
        # Third one-off is still open and remains a one-off; a new normal trade
        # can now become the new anchor while that one-off is open.
        next_admit = await self._admit(coordinator, "US2000_N")
        self.assertEqual("ladder", next_admit["kind"])
        self.assertEqual(7.0, next_admit["stake"])
        self.assertEqual(2, next_admit["level"])

    async def test_cautious_is_always_non_ladder_one_off(self) -> None:
        coordinator = AccountCoordinator(self._settings())
        await self._seed_ladder_level(coordinator, 3)
        risk = await coordinator.risk_state("US2000_N")
        self.assertEqual(3, risk["current_level"])
        # Cautious while flat: fixed base stake, no anchor, no ladder mutation.
        cautious = await self._admit(coordinator, "US2000_N", cautious=True)
        self.assertTrue(cautious["allowed"])
        self.assertEqual("cautious_one_off", cautious["kind"])
        self.assertTrue(cautious["one_off"])
        self.assertFalse(cautious["ladder_eligible"])
        self.assertEqual(3.0, cautious["stake"])
        self.assertEqual(1, cautious["level"])
        await self._confirm(coordinator, cautious["token"], "US2000_N", "cautious-1")
        # While cautious one-off is open there is no ladder anchor, so a normal
        # trade becomes the ladder anchor at the existing rung.
        normal = await self._admit(coordinator, "XAUUSD_op")
        self.assertEqual("ladder", normal["kind"])
        self.assertEqual(15.0, normal["stake"])
        self.assertEqual(3, normal["level"])
        # Cautious win or loss never mutates ladder.
        settled = await self._settle(
            coordinator,
            cautious["token"],
            "US2000_N",
            "win",
            profit=2.58,
            trade_id="cautious-1",
        )
        self.assertEqual("ignored_cautious_one_off", settled["ladder_effect"])
        self.assertEqual(3, settled["state"]["current_level"])
        # And a cautious trade while anchor is open is also ignored for ladder.
        cautious2 = await self._admit(coordinator, "USOUSD_op", cautious=True)
        self.assertEqual("cautious_one_off", cautious2["kind"])
        await self._confirm(coordinator, normal["token"], "XAUUSD_op", "ladder-3")
        await self._confirm(coordinator, cautious2["token"], "USOUSD_op", "cautious-2")
        loss2 = await self._settle(
            coordinator,
            cautious2["token"],
            "USOUSD_op",
            "loss",
            profit=-3.0,
            trade_id="cautious-2",
        )
        self.assertEqual("ignored_cautious_one_off", loss2["ladder_effect"])
        self.assertEqual(3, loss2["state"]["current_level"])

    async def test_anchor_cancel_releases_anchor_without_ladder_change(self) -> None:
        coordinator = AccountCoordinator(self._settings())
        await self._seed_ladder_level(coordinator, 2)
        anchor = await self._admit(coordinator, "US2000_N")
        self.assertEqual("ladder", anchor["kind"])
        self.assertEqual(7.0, anchor["stake"])
        oneoff = await self._admit(coordinator, "XAUUSD_op")
        self.assertEqual("concurrent_one_off", oneoff["kind"])
        cancelled = await coordinator.cancel_order(anchor["token"])
        self.assertTrue(cancelled["cleared_anchor"])
        self.assertEqual(2, (await coordinator.risk_state("US2000_N"))["current_level"])
        # Existing one-off is not promoted; next normal becomes anchor.
        next_anchor = await self._admit(coordinator, "USOUSD_op")
        self.assertEqual("ladder", next_anchor["kind"])
        self.assertEqual(7.0, next_anchor["stake"])
        self.assertEqual(2, next_anchor["level"])

    async def test_max_concurrent_policy_cap_and_account_cap(self) -> None:
        raw = json.loads(self.settings_path.read_text(encoding="utf-8"))
        raw["accounts"]["tournament2"]["max_open_trades"] = 5
        raw["accounts"]["tournament2"]["martingale"]["max_concurrent_trades"] = 2
        self.settings_path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
        settings = self._settings()
        self.assertEqual(2, settings.execution.max_open_trades)
        self.assertEqual(2, settings.execution.martingale.max_concurrent_trades)
        coordinator = AccountCoordinator(settings)
        self.assertEqual(2, coordinator.max_open_trades)
        self.assertEqual(5, coordinator.configured_max_open_trades)
        first = await self._admit(coordinator, "US2000_N")
        second = await self._admit(coordinator, "XAUUSD_op")
        third = await self._admit(coordinator, "USOUSD_op")
        self.assertTrue(first["allowed"])
        self.assertTrue(second["allowed"])
        self.assertFalse(third["allowed"])
        self.assertEqual("account_open_trade", third["reason"])

    async def test_graceful_shutdown_resets_ladder_and_persists_level_one(self) -> None:
        coordinator = AccountCoordinator(self._settings())
        await self._seed_ladder_level(coordinator, 3)
        self.assertEqual(3, (await coordinator.risk_state("US2000_N"))["current_level"])
        journal_path = self.root / "data" / "trade" / "tournament2-martingale.jsonl"
        self.assertTrue(journal_path.is_file())
        await coordinator.admit_order(
            run_id="r1", symbol="US2000_N", stake=15, direction="CALL", mode="live"
        )
        reset = await coordinator.reset_ladder("graceful_shutdown")
        self.assertTrue(reset["ok"])
        self.assertEqual(
            1, (await coordinator.risk_state("US2000_N"))["current_level"]
        )
        persisted = json.loads(
            (self.root / "data" / "trade" / "martingale-state.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertNotIn("live:tournament2:ACCOUNT", persisted.get("states", {}))
        events = [
            json.loads(line)["event"]
            for line in journal_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertIn("ladder_admit", events)
        self.assertIn("ladder_settle_applied", events)
        self.assertGreaterEqual(events.count("ladder_reset"), 2)

    async def test_lane_scope_ladders_independent_and_reset(self) -> None:
        raw = json.loads(self.settings_path.read_text(encoding="utf-8"))
        raw["accounts"]["tournament2"]["martingale"]["scope"] = "lane"
        self.settings_path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
        coordinator = AccountCoordinator(self._settings())
        self.assertEqual("lane", coordinator.martingale_scope)
        us = await self._admit(coordinator, "US2000_N")
        xau = await self._admit(coordinator, "XAUUSD_op")
        self.assertEqual("ladder", us["kind"])
        self.assertEqual("ladder", xau["kind"])
        self.assertEqual(3.0, us["stake"])
        self.assertEqual(3.0, xau["stake"])
        await self._confirm(coordinator, us["token"], "US2000_N", "us-1")
        await self._confirm(coordinator, xau["token"], "XAUUSD_op", "xau-1")
        loss = await self._settle(
            coordinator, us["token"], "US2000_N", "loss", profit=-3.0, trade_id="us-1"
        )
        self.assertEqual("level_up", loss["policy_outcome"])
        self.assertEqual(2, (await coordinator.risk_state("US2000_N"))["current_level"])
        self.assertEqual(1, (await coordinator.risk_state("XAUUSD_op"))["current_level"])
        # Cautious lane trade is fixed one-off and never mutates lane ladder.
        cautious = await self._admit(coordinator, "US2000_N", cautious=True)
        self.assertEqual("cautious_one_off", cautious["kind"])
        self.assertEqual(3.0, cautious["stake"])
        self.assertEqual(1, cautious["level"])
        await self._confirm(coordinator, cautious["token"], "US2000_N", "cautious-lane")
        csettle = await self._settle(
            coordinator,
            cautious["token"],
            "US2000_N",
            "loss",
            profit=-3.0,
            trade_id="cautious-lane",
        )
        self.assertEqual("ignored_cautious_one_off", csettle["ladder_effect"])
        self.assertEqual(2, (await coordinator.risk_state("US2000_N"))["current_level"])
        # Second XAU anchor remains independent and can advance its own ladder.
        await self._settle(
            coordinator, xau["token"], "XAUUSD_op", "loss", profit=-3.0, trade_id="xau-1"
        )
        self.assertEqual(2, (await coordinator.risk_state("XAUUSD_op"))["current_level"])
        await coordinator.reset_ladder("graceful_shutdown")
        self.assertEqual(1, (await coordinator.risk_state("US2000_N"))["current_level"])
        self.assertEqual(1, (await coordinator.risk_state("XAUUSD_op"))["current_level"])




class MartingaleExecutionQuoteTest(unittest.IsolatedAsyncioTestCase):
    async def test_blitz_uses_coordinator_one_off_quote_instead_of_local_stale_stake(self) -> None:
        import contextlib
        import io
        from dataclasses import replace
        from unittest import mock

        from engines.contracts import RuntimeState
        from engines.execution.blitz import BlitzExecutionEngine
        from engines.risk.stake import MartingaleStateStore, martingale_state_key, martingale_state_path
        from tests.paper_helpers import make_signal, write_settings
        from tests.test_execution_blitz import (
            FakeBrokerClient,
            make_order,
            make_settlement,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = write_settings(
                root,
                mode="demo",
                payout=None,
                active_id=2148,
                engine="cycle_driven",
                execution={
                    "stake": 3.0,
                    "martingale": {
                        "enabled": True,
                        "max_level": 4,
                        "amounts": {"level_1": 3, "level_2": 7, "level_3": 15, "level_4": 33},
                        "on_bust": "reset",
                        "halt_scope": "lane",
                        "scope": "account",
                        "max_concurrent_trades": 3,
                    },
                },
            )
            # Simulate a carried ladder state that would price a local trade at $15.
            key = martingale_state_key(settings, "BTCUSD_otc")
            MartingaleStateStore(martingale_state_path(settings)).save(
                key,
                {
                    "level": 3,
                    "consecutive_losses": 2,
                    "max_level": 4,
                    "busts": 0,
                    "last_outcome": "loss",
                    "recovered_streaks": 0,
                    "halted": False,
                    "halt_reason": None,
                    "halt_scope": "lane",
                },
            )

            class FakeCoordinator:
                def __init__(self) -> None:
                    self.admit_calls: list[dict] = []
                    self.state = {
                        "current_level": 3,
                        "current_amount": 15.0,
                        "consecutive_losses": 2,
                        "busts": 0,
                        "halted": False,
                        "account_halted": False,
                        "lane_halted": False,
                        "kill_switch": False,
                        "halt_reason": None,
                        "halt_scope": None,
                    }

                async def risk_state(self, symbol):
                    return dict(self.state)

                async def admit_order(self, **kw):
                    self.admit_calls.append(dict(kw))
                    return {
                        "ok": True,
                        "allowed": True,
                        "token": "tok-concurrent",
                        "stake": 3.0,
                        "level": 1,
                        "kind": "concurrent_one_off",
                        "one_off": True,
                        "ladder_eligible": False,
                        "generation": 1,
                        "reason": "concurrent_one_off",
                        "state": dict(self.state),
                    }

                async def confirm_order(self, token, **kw):
                    return {"ok": True, "token": token, "state": dict(self.state)}

                async def settle_order(self, token, **kw):
                    return {
                        "ok": True,
                        "token": token,
                        "state": dict(self.state),
                        "policy_outcome": "unchanged",
                        "ladder_effect": "ignored_concurrent_one_off",
                        "ladder_kind": "concurrent_one_off",
                        "level_before": 3,
                        "level_after": 3,
                        "halt_scope": "lane",
                    }

                async def cancel_order(self, token):
                    return {"ok": True, "cancelled": True}

                async def halt(self, reason, **_kw):
                    return {"ok": True}

            order = replace(make_order(), stake=3.0)
            client = FakeBrokerClient(order=order, settlement=make_settlement())
            from iqoption_api.models import Balance

            client.balance_value = Balance(
                id=108121381, amount=100.0, currency="USD", type=4
            )
            coordinator = FakeCoordinator()
            client.coordinator = coordinator  # type: ignore[attr-defined]
            state = RuntimeState(
                asset="BTCUSD_otc", is_running=True, run_id="r", run_source="paper"
            )
            engine = BlitzExecutionEngine(
                settings, client, state, active_id=2148, run_id="r"
            )
            await engine.start()
            signal = make_signal(signal_expires_at=10_000.0)
            trade = await engine.on_signal(signal, 100.0, 100.0)
            self.assertIsNotNone(trade)
            assert trade is not None
            self.assertEqual(1, len(coordinator.admit_calls))
            # Local RiskEngine still saw the stale rung ($15); the
            # coordinator's quote is authoritative for the actual buy.
            self.assertEqual(15.0, coordinator.admit_calls[0]["stake"])
            self.assertFalse(coordinator.admit_calls[0]["cautious"])
            self.assertEqual(3.0, client.buy_calls[0]["stake"])
            self.assertEqual(3.0, trade.stake)
            self.assertEqual(1, trade.martingale_level)
            await engine._settle_task
            await engine.on_tick(160.0, 101.0)

    def test_martingale_cli_max_concurrent(self) -> None:
        import contextlib
        import io
        from unittest import mock

        from tools.martingale import cli as martingale_cli
        from tests.paper_helpers import write_settings

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_settings(
                root,
                mode="live",
                payout=None,
                execution={
                    "stake": 3.0,
                    "demo_only": False,
                    "live_balance_id": 900000001,
                },
            )
            out = io.StringIO()
            with mock.patch.object(martingale_cli, "ROOT", root), contextlib.redirect_stdout(out):
                code = martingale_cli.main(
                    [
                        "set",
                        "test",
                        "--stake",
                        "3",
                        "--max-level",
                        "4",
                        "--scope",
                        "account",
                        "--max-concurrent-trades",
                        "2",
                        "--enable",
                        "--json",
                    ]
                )
            self.assertEqual(0, code)
            raw = json.loads((root / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(
                2, raw["accounts"]["test"]["martingale"]["max_concurrent_trades"]
            )
            out = io.StringIO()
            with mock.patch.object(martingale_cli, "ROOT", root), contextlib.redirect_stdout(out):
                code = martingale_cli.main(["show", "test", "--json"])
            self.assertEqual(0, code)
            payload = json.loads(out.getvalue())
            self.assertEqual(2, payload["max_concurrent_trades"])


class MartingalePolicySettingsTest(unittest.TestCase):
    def test_settings_parse_and_validate_max_concurrent(self) -> None:
        real = load_settings(
            "settings.json", account="tournament2", repo_root=ROOT
        )
        self.assertEqual(3, real.execution.martingale.max_concurrent_trades)
        self.assertEqual(3, real.execution.martingale.scope == "account" and real.execution.max_open_trades)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = _write_real_settings_copy(root, port=free_port(), account="tournament2")
            raw = json.loads(path.read_text(encoding="utf-8"))
            for bad in (0, -1, "x", True):
                raw["accounts"]["tournament2"]["martingale"]["max_concurrent_trades"] = bad
                path.write_text(json.dumps(raw), encoding="utf-8")
                with self.assertRaises(Exception):
                    load_settings(path, account="tournament2", repo_root=ROOT)


if __name__ == "__main__":
    unittest.main()
