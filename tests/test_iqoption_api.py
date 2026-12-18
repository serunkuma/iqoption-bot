"""Tests for the IQ Option API: protocol shapes, limits, journal."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from iqoption_api import protocol
from iqoption_api.client import IQClient, parse_positions_strict
from iqoption_api.errors import (
    BalanceMismatch,
    CapExceeded,
    KillSwitch,
    NoBalance,
    NotDemo,
    PayoutBelowFloor,
    PositionUnreadable,
)
from iqoption_api.journal import OrderJournal
from iqoption_api.models import Balance, Position, Settlement
from iqoption_api.orders import OrderLimits, check_limits
from iqoption_api.session import merge_balances, select_balance


class RequestBuildersTest(unittest.TestCase):
    def test_get_balances_matches_the_capture(self) -> None:
        frame = protocol.build_get_balances(request_id=900002)
        self.assertEqual("sendMessage", frame["name"])
        self.assertEqual("900002", frame["request_id"])
        message = frame["msg"]
        self.assertEqual("internal-billing.get-balances", message["name"])
        self.assertEqual("1.0", message["version"])
        self.assertEqual([1, 4, 2], message["body"]["types_ids"])

    def test_get_positions_matches_the_capture(self) -> None:
        frame = protocol.build_get_positions(request_id=900003, balance_id=108121381)
        message = frame["msg"]
        self.assertEqual("portfolio.get-positions", message["name"])
        self.assertEqual("4.0", message["version"])
        self.assertEqual(108121381, message["body"]["user_balance_id"])
        self.assertEqual(["blitz-option"], message["body"]["instrument_types"])

    def test_get_history_positions_matches_the_capture(self) -> None:
        frame = protocol.build_get_history_positions(
            request_id=900005,
            user_id=1000001,
            balance_id=108121381,
            start=1797565600,
            end=1797567000,
        )
        self.assertEqual("sendMessage", frame["name"])
        self.assertEqual("900005", frame["request_id"])
        message = frame["msg"]
        self.assertEqual("portfolio.get-history-positions", message["name"])
        self.assertEqual("2.0", message["version"])
        body = message["body"]
        self.assertEqual(1000001, body["user_id"])
        self.assertEqual(108121381, body["user_balance_id"])
        self.assertEqual(["blitz-option"], body["instrument_types"])
        self.assertEqual(1797565600, body["start"])
        self.assertEqual(1797567000, body["end"])

    def test_history_positions_fixture_parses_closed_blitz_results(self) -> None:
        frame = json.loads(
            (
                Path(__file__).resolve().parent
                / "fixtures"
                / "history_positions_blitz.json"
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(2, len(protocol.parse_history_positions(frame)))
        won = protocol.parse_history_settlement(frame, 14552024209)
        assert won is not None
        self.assertEqual("win", won.result)
        self.assertAlmostEqual(5.55, won.profit)
        self.assertAlmostEqual(3.0, won.amount)
        self.assertAlmostEqual(289.746525, won.open_price)
        self.assertAlmostEqual(289.104955, won.expiration_value)
        self.assertAlmostEqual(2.55, won.net)
        lost = protocol.parse_history_settlement(frame, 14552018722)
        assert lost is not None
        self.assertEqual("loose", lost.result)
        self.assertAlmostEqual(0.0, lost.profit)
        self.assertAlmostEqual(3.0, lost.amount)
        self.assertAlmostEqual(1222.6315, lost.expiration_value)
        self.assertAlmostEqual(-3.0, lost.net)
        self.assertIsNone(protocol.parse_history_settlement(frame, 14552018723))

        open_row = dict(frame["msg"]["positions"][0])
        open_row["status"] = "open"
        self.assertIsNone(
            protocol.settlement_from_history_position(open_row, 14552024209)
        )

    def test_reconcile_settlement_uses_history_reply(self) -> None:
        async def run() -> None:
            from iqoption_api.transport import CAPTURE_SOURCE, ExtensionBridge

            fixture = json.loads(
                (
                    Path(__file__).resolve().parent
                    / "fixtures"
                    / "history_positions_blitz.json"
                ).read_text(encoding="utf-8")
            )
            bridge = ExtensionBridge()
            requests: list[dict] = []

            async def fake_send_frame(frame, **kwargs):
                requests.append(dict(frame))
                reply = json.loads(json.dumps(fixture))
                reply["request_id"] = frame["request_id"]
                bridge._handle(
                    json.dumps(
                        {
                            "source": CAPTURE_SOURCE,
                            "direction": "in",
                            "payload": json.dumps(reply),
                        }
                    )
                )
                return 1

            bridge.send_frame = fake_send_frame
            client = IQClient()
            client.bridge = bridge
            settlement = await client.reconcile_settlement(
                14552018722,
                balance_id=108121381,
                user_id=1000001,
                created=1797565653,
                timeout=0.5,
            )
            self.assertIsNotNone(settlement)
            assert settlement is not None
            self.assertEqual("loose", settlement.result)
            self.assertAlmostEqual(-3.0, settlement.net)
            self.assertEqual(1, len(requests))
            self.assertEqual(
                "portfolio.get-history-positions",
                requests[0]["msg"]["name"],
            )
            self.assertEqual(
                ["blitz-option"],
                requests[0]["msg"]["body"]["instrument_types"],
            )
            self.assertEqual(1000001, client._user_id)

        asyncio.run(run())

    def test_get_trading_params_matches_the_capture(self) -> None:
        frame = protocol.build_get_trading_params(
            request_id=900004, instrument_type="blitz-option"
        )
        message = frame["msg"]
        self.assertEqual("trading-settings.get-trading-group-params", message["name"])
        self.assertEqual("2.0", message["version"])
        self.assertEqual("blitz-option", message["body"]["instrument_type"])

    def test_parse_trading_params_converts_commission_to_payout(self) -> None:
        frame = {
            "name": "trading-params",
            "msg": {
                "commissions": [
                    {"active_id": 1897, "value": 17},
                    {"active_id": 2148, "value": 15},
                ]
            },
        }
        # Commission 15 is accepted as profit_percent 85 (verified live).
        self.assertEqual(85, protocol.parse_trading_params(frame, 2148))
        self.assertEqual(15, protocol.parse_commission(frame, 2148))
        self.assertIsNone(protocol.parse_trading_params(frame, 9999))
        self.assertIsNone(protocol.parse_trading_params({"name": "other"}, 2148))

    def test_parse_actual_commission_from_a_rate_rejection(self) -> None:
        frame = {
            "name": "option",
            "msg": {
                "message": "The option has not been purchased because of the "
                "profit rate change.",
                "result": {
                    "actual_commission": {"active_id": 2148, "commission": 15},
                    "request_id": None,
                },
            },
        }
        self.assertEqual((2148, 15), protocol.parse_actual_commission(frame))
        self.assertIsNone(
            protocol.parse_actual_commission({"name": "option", "msg": {"id": 1}})
        )

    def test_parse_option_error_reads_the_broker_message(self) -> None:
        frame = {
            "name": "option",
            "msg": {"message": "Cannot purchase an option (active is suspended)"},
        }
        self.assertEqual(
            "Cannot purchase an option (active is suspended)",
            protocol.parse_option_error(frame),
        )
        self.assertIsNone(
            protocol.parse_option_error({"name": "option", "msg": {"id": 1}})
        )
        self.assertIsNone(protocol.parse_option_error({"name": "result"}))

    def test_parse_balances_list(self) -> None:
        frame = {
            "name": "balances",
            "request_id": "5",
            "msg": [
                {"id": 1, "type": 1, "amount": 0, "currency": "USD"},
                {"id": 108121381, "type": 4, "amount": 9994.99, "currency": "USD"},
            ],
        }
        parsed = protocol.parse_balances_frame(frame)
        self.assertEqual(2, len(parsed))
        self.assertTrue(any(balance.is_demo for balance in parsed))

    def test_parse_positions_list(self) -> None:
        frame = {"name": "positions", "msg": {"positions": [], "total": 0, "limit": 30}}
        self.assertEqual([], protocol.parse_positions_frame(frame))

    def test_parse_positions_list_with_rows(self) -> None:
        frame = {
            "name": "positions",
            "msg": {
                "positions": [
                    {
                        "id": "abc",
                        "instrument_type": "blitz-option",
                        "open_price": 185.1,
                        "current_price": 185.2,
                        "pnl": 0.1,
                        "expected_profit": 1.85,
                    }
                ]
            },
        }
        positions = protocol.parse_positions_frame(frame)
        self.assertEqual(1, len(positions))
        self.assertEqual("abc", positions[0].id)

    def test_unreadable_positions_refuse_to_look_flat(self) -> None:
        frame = {
            "name": "positions",
            "msg": {"positions": [{"unexpected": "shape"}]},
        }
        with self.assertRaises(PositionUnreadable):
            parse_positions_strict(frame, "positions")

    def test_empty_positions_are_flat(self) -> None:
        frame = {"name": "positions", "msg": {"positions": [], "total": 0}}
        self.assertEqual([], parse_positions_strict(frame, "positions"))


class BuildOrderTest(unittest.TestCase):
    def frame(self, **overrides):
        params = dict(
            request_id=900001,
            balance_id=108121381,
            active_id=2148,
            direction="call",
            stake=1.0,
            price=185.164065,
            payout=86,
            expiration_size=30,
            expired=1797167095,
        )
        params.update(overrides)
        return protocol.build_open_option(**params)

    def test_matches_the_captured_shape(self) -> None:
        frame = self.frame()
        self.assertEqual("sendMessage", frame["name"])
        self.assertEqual("900001", frame["request_id"])
        message = frame["msg"]
        self.assertEqual("binary-options.open-option", message["name"])
        self.assertEqual("2.0", message["version"])
        body = message["body"]
        self.assertEqual(12, body["option_type_id"])
        self.assertEqual(2148, body["active_id"])
        self.assertEqual("call", body["direction"])
        self.assertEqual(1797167095, body["expired"])
        self.assertEqual(1.0, body["price"])
        self.assertEqual(185164065, body["value"])
        self.assertEqual(86, body["profit_percent"])
        self.assertEqual(30, body["expiration_size"])

    def test_value_is_price_scaled_by_a_million(self) -> None:
        self.assertEqual(185000000, self.frame(price=185.0)["msg"]["body"]["value"])

    def test_direction_is_lowercased(self) -> None:
        self.assertEqual("put", self.frame(direction="PUT")["msg"]["body"]["direction"])

    def test_payout_is_omitted_when_none(self) -> None:
        body = self.frame(payout=None)["msg"]["body"]
        self.assertNotIn("profit_percent", body)
        self.assertIn("profit_percent", self.frame()["msg"]["body"])

    def test_invalid_inputs_are_rejected(self) -> None:
        for bad in (
            {"direction": "sideways"},
            {"stake": 0},
            {"price": 0},
            {"expiration_size": 0},
        ):
            with self.assertRaises(ValueError):
                self.frame(**bad)


class ParseTest(unittest.TestCase):
    def test_time_sync(self) -> None:
        self.assertEqual(
            1797166989594, protocol.parse_time_sync({"name": "timeSync", "msg": 1797166989594})
        )
        self.assertIsNone(protocol.parse_time_sync({"name": "other", "msg": 1}))

    def test_balances_both_shapes(self) -> None:
        billing = {
            "name": "balance-changed",
            "msg": {"current_balance": {"id": 108121381, "amount": 9994.99, "currency": "USD"}},
        }
        portfolio = {
            "name": "balance-changed",
            "msg": {"id": 108121381, "type": 4, "currency": "USD", "cash": "9994.99"},
        }
        first = protocol.parse_balances(billing)
        second = protocol.parse_balances(portfolio)
        self.assertEqual(1, len(first))
        self.assertEqual(1, len(second))
        merged = merge_balances(first + second)
        self.assertEqual(1, len(merged))
        self.assertTrue(merged[0].is_demo)
        self.assertAlmostEqual(9994.99, merged[0].amount)

    def test_option_frame(self) -> None:
        frame = {
            "request_id": "145",
            "name": "option",
            "msg": {
                "id": 14538376663,
                "type": "blitz",
                "act": 2148,
                "direction": "call",
                "price": 1,
                "value": 185.165875,
                "exp": 1797167096,
                "created": 1797167066,
            },
        }
        order = protocol.parse_option(frame)
        assert order is not None
        self.assertEqual(14538376663, order.option_id)
        self.assertEqual(30, order.expiration_size)
        self.assertEqual("blitz", order.option_type)

    def test_position_changed_opened_and_settled(self) -> None:
        def frame(result: str, profit=None):
            return {
                "name": "position-changed",
                "msg": {
                    "raw_event": {
                        "binary_options_option_changed1": {
                            "option_id": 14538376663,
                            "result": result,
                            "amount": 1,
                            "profit_amount": profit,
                            "value": 185.165875,
                            "expiration_value": 184.607435,
                        }
                    }
                },
            }

        opened = protocol.parse_position_changed(frame("opened"))
        assert opened is not None
        self.assertEqual("opened", opened["result"])

        lost = protocol.parse_position_changed(frame("loose", 0))
        assert lost is not None
        self.assertEqual("loose", lost["result"])

    def test_positions_state(self) -> None:
        frame = {
            "name": "positions-state",
            "msg": {
                "positions": [
                    {
                        "id": "8c69bcf1",
                        "instrument_type": "blitz-option",
                        "current_price": 185.4,
                        "pnl": -0.93,
                        "open_price": 185.47,
                        "expected_profit": 1.85,
                    }
                ],
                "expires_in": 56,
            },
        }
        positions = protocol.parse_positions_state(frame)
        self.assertEqual(1, len(positions))
        self.assertEqual(56, positions[0].expires_in)

    def test_last_price(self) -> None:
        frame = {
            "name": "candle-generated",
            "msg": {"active_id": 2148, "close": 185.5, "at": 1797167100_000000000},
        }
        self.assertEqual((2148, 185.5, 1797167100.0), protocol.parse_last_price(frame))

    def test_last_price_without_at_has_no_timestamp(self) -> None:
        frame = {"name": "candle-generated", "msg": {"active_id": 2148, "close": 185.5}}
        self.assertEqual((2148, 185.5, None), protocol.parse_last_price(frame))

    def test_tick_stream_price(self) -> None:
        frame = {
            "name": "candles-generated",
            "msg": {"active_id": 2148, "value": 186.592995, "at": 1797170343000000000},
        }
        self.assertEqual(
            (2148, 186.592995, 1797170343.0), protocol.parse_last_price(frame)
        )

    def test_unrelated_frames_carry_no_price(self) -> None:
        self.assertIsNone(protocol.parse_last_price({"name": "timeSync", "msg": 1}))

    def test_option_reports_the_actual_payout(self) -> None:
        frame = {
            "name": "option",
            "msg": {
                "id": 1,
                "act": 2148,
                "direction": "call",
                "price": 1,
                "value": 186.593615,
                "created": 1797170343,
                "exp": 1797170403,
                "type": "blitz",
                "profit_income": 185,
            },
        }
        order = protocol.parse_option(frame)
        assert order is not None
        self.assertEqual(85, order.payout_percent)
        self.assertEqual(60, order.expiration_size)
        self.assertIn("payout=85%", order.describe())


class TransportTest(unittest.TestCase):
    def bridge_with(self, *frames: dict):
        from iqoption_api.transport import CAPTURE_SOURCE, ExtensionBridge

        bridge = ExtensionBridge()
        for frame in frames:
            bridge._handle(
                json.dumps(
                    {
                        "source": CAPTURE_SOURCE,
                        "direction": "in",
                        "payload": json.dumps(frame),
                    }
                )
            )
        return bridge

    def test_price_within_the_age_limit_is_used(self) -> None:
        bridge = self.bridge_with(
            {"name": "candle-generated", "msg": {"active_id": 2148, "close": 186.5}}
        )
        self.assertEqual(186.5, bridge.last_price(2148, max_age=5.0))

    def test_price_not_received_recently_is_refused(self) -> None:
        import time as _time

        bridge = self.bridge_with(
            {"name": "candle-generated", "msg": {"active_id": 2148, "close": 186.5}}
        )
        seq, direction, data, _recv = bridge.frames[-1]
        bridge.frames[-1] = (seq, direction, data, _time.time() - 120)
        self.assertIsNone(bridge.last_price(2148, max_age=5.0))
        # Without an age limit the price is still readable.
        self.assertEqual(186.5, bridge.last_price(2148))

    def test_clear_forgets_replayed_frames(self) -> None:
        bridge = self.bridge_with(
            {"name": "candle-generated", "msg": {"active_id": 2148, "close": 186.5}}
        )
        bridge.clear()
        self.assertIsNone(bridge.last_price(2148))

    def test_other_assets_are_not_matched(self) -> None:
        bridge = self.bridge_with(
            {"name": "candle-generated", "msg": {"active_id": 1, "close": 1.0}}
        )
        self.assertIsNone(bridge.last_price(2148))

    def test_time_sync_samples_keep_receive_times(self) -> None:
        bridge = self.bridge_with(
            {"name": "timeSync", "msg": 1797170343000},
            {"name": "timeSync", "msg": 1797170344000},
        )
        samples = bridge.time_sync_samples()
        self.assertEqual(2, len(samples))
        self.assertEqual(1797170344000, samples[-1][0])
        self.assertGreater(samples[-1][1], 0)

    def test_offset_is_measured_from_receive_time(self) -> None:
        import time as _time

        from iqoption_api.client import IQClient

        now_ms = int(_time.time() * 1000)
        bridge = self.bridge_with({"name": "timeSync", "msg": now_ms - 5000})
        client = IQClient()
        client.bridge = bridge
        offset = asyncio.run(client.sync_time(samples=1, timeout=0.2))
        # The server is 5 s behind local time, plus a few ms of jitter.
        self.assertAlmostEqual(-5000, offset, delta=2000)
        self.assertAlmostEqual(now_ms / 1000 - 5, client.server_now(), delta=2)

    def test_implausible_offset_is_ignored(self) -> None:
        from iqoption_api.client import IQClient

        bridge = self.bridge_with({"name": "timeSync", "msg": 1_000_000})
        client = IQClient()
        client.bridge = bridge
        self.assertEqual(0, asyncio.run(client.sync_time(samples=1, timeout=0.2)))

    def test_short_expiry_refusal_is_explained(self) -> None:
        from iqoption_api.client import IQClient

        text = IQClient._explain_refusal(
            "Cannot purchase an option (active is suspended)", 1
        )
        self.assertIn("smallest Blitz expiry is 30s", text)
        plain = IQClient._explain_refusal(
            "Cannot purchase an option (active is suspended)", 30
        )
        self.assertNotIn("smallest Blitz expiry", plain)

    def test_minimum_blitz_expiry_is_thirty_seconds(self) -> None:
        self.assertEqual(30, protocol.MIN_BLITZ_EXPIRATION)

    def test_wait_settlement_accepts_draw_result_aliases(self) -> None:
        from iqoption_api.client import IQClient

        def position_changed(result: str) -> dict:
            return {
                "name": "position-changed",
                "msg": {
                    "raw_event": {
                        "binary_options_option_changed1": {
                            "option_id": 777,
                            "result": result,
                            "amount": 5.0,
                            "profit_amount": 5.0,
                            "value": 7010.305,
                            "expiration_value": 7010.305,
                        }
                    }
                },
            }

        for result in ("draw", "equal", "tie", "EQUAL"):
            with self.subTest(result=result):
                bridge = self.bridge_with(position_changed(result))
                client = IQClient()
                client.bridge = bridge
                settlement = asyncio.run(
                    client.wait_settlement(777, timeout=0.05)
                )
                self.assertIsNotNone(settlement)
                assert settlement is not None
                self.assertEqual(result.strip().lower(), settlement.result)
                self.assertAlmostEqual(0.0, settlement.net)

    def test_wait_settlement_ignores_opened_and_other_option(self) -> None:
        from iqoption_api.client import IQClient

        def position_changed(option_id: int, result: str) -> dict:
            return {
                "name": "position-changed",
                "msg": {
                    "raw_event": {
                        "binary_options_option_changed1": {
                            "option_id": option_id,
                            "result": result,
                            "amount": 5.0,
                            "profit_amount": 0.0,
                        }
                    }
                },
            }

        for frame in (
            position_changed(777, "opened"),
            position_changed(778, "win"),
        ):
            with self.subTest(frame=frame):
                bridge = self.bridge_with(frame)
                client = IQClient()
                client.bridge = bridge
                self.assertIsNone(
                    asyncio.run(client.wait_settlement(777, timeout=0.05))
                )

    def test_request_ids_are_never_reused(self) -> None:
        from iqoption_api.client import IQClient

        client = IQClient()
        first = client._next_request_id()
        second = client._next_request_id()
        self.assertEqual(first + 1, second)


class BalanceSelectionTest(unittest.TestCase):
    def test_demo_is_type_four(self) -> None:
        balances = [
            Balance(id=1, amount=100.0, currency="USD", type=1),
            Balance(id=108121381, amount=9994.99, currency="USD", type=4),
        ]
        self.assertEqual(108121381, select_balance(balances, demo=True).id)

    def test_missing_demo_raises(self) -> None:
        with self.assertRaises(NotDemo):
            select_balance([Balance(id=1, amount=1.0, type=1)], demo=True)

    def test_pinned_id_selects_the_exact_real_account(self) -> None:
        balances = [
            Balance(id=12633665, amount=0.0, currency="USD", type=1),
            Balance(id=900000001, amount=66.22, currency="USD", type=2),
            Balance(id=108121381, amount=9986.24, currency="USD", type=4),
        ]
        chosen = select_balance(
            balances, demo=False, balance_id=900000001
        )
        self.assertEqual(900000001, chosen.id)
        self.assertEqual(66.22, chosen.amount)

    def test_pinned_id_with_the_wrong_type_raises(self) -> None:
        balances = [
            Balance(id=108121381, amount=9986.24, currency="USD", type=4),
        ]
        with self.assertRaises(BalanceMismatch):
            select_balance(balances, demo=False, balance_id=108121381)

    def test_pinned_id_that_is_absent_raises(self) -> None:
        balances = [
            Balance(id=12633665, amount=0.0, currency="USD", type=1),
        ]
        with self.assertRaises(NoBalance):
            select_balance(balances, demo=False, balance_id=900000001)


class LimitsTest(unittest.TestCase):
    def balance(self, type_: int = 4) -> Balance:
        return Balance(id=108121381, amount=100.0, currency="USD", type=type_)

    def test_accepts_a_normal_order(self) -> None:
        check_limits(
            OrderLimits(max_stake=1.0),
            stake=1.0,
            open_positions=0,
            trades_this_session=0,
            balance=self.balance(),
        )

    def test_stake_cap(self) -> None:
        with self.assertRaises(CapExceeded):
            check_limits(
                OrderLimits(max_stake=1.0),
                stake=5.0,
                open_positions=0,
                trades_this_session=0,
                balance=self.balance(),
            )

    def test_one_open_position(self) -> None:
        with self.assertRaises(CapExceeded):
            check_limits(
                OrderLimits(max_stake=1.0, max_open_positions=1),
                stake=1.0,
                open_positions=1,
                trades_this_session=0,
                balance=self.balance(),
            )

    def test_session_trade_cap(self) -> None:
        with self.assertRaises(CapExceeded):
            check_limits(
                OrderLimits(max_stake=1.0, max_trades_per_session=2),
                stake=1.0,
                open_positions=0,
                trades_this_session=2,
                balance=self.balance(),
            )

    def test_demo_only_blocks_a_real_balance(self) -> None:
        with self.assertRaises(CapExceeded):
            check_limits(
                OrderLimits(max_stake=1.0, demo_only=True),
                stake=1.0,
                open_positions=0,
                trades_this_session=0,
                balance=self.balance(type_=1),
            )

    def test_kill_switch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            flag = Path(tmp) / "KILL"
            flag.write_text("stop", encoding="utf-8")
            with self.assertRaises(KillSwitch):
                check_limits(
                    OrderLimits(max_stake=1.0, kill_switch_path=flag),
                    stake=1.0,
                    open_positions=0,
                    trades_this_session=0,
                    balance=self.balance(),
                )


class SettlementModelTest(unittest.TestCase):
    def test_win_net_is_profit_minus_stake(self) -> None:
        settlement = Settlement(
            option_id=1,
            result="win",
            profit=1.85,
            amount=1.0,
            open_price=185.0,
            expiration_value=185.1,
        )
        self.assertAlmostEqual(0.85, settlement.net)
        self.assertTrue(settlement.won)

    def test_loss_net_is_the_stake(self) -> None:
        settlement = Settlement(
            option_id=1,
            result="loose",
            profit=0.0,
            amount=1.0,
            open_price=185.0,
            expiration_value=184.6,
        )
        self.assertAlmostEqual(-1.0, settlement.net)
        self.assertTrue(settlement.lost)

    def test_draw_net_is_zero(self) -> None:
        for result in ("equal", "draw", "tie"):
            with self.subTest(result=result):
                settlement = Settlement(
                    option_id=1,
                    result=result,
                    profit=1.0,
                    amount=1.0,
                    open_price=185.0,
                    expiration_value=185.0,
                )
                self.assertAlmostEqual(0.0, settlement.net)
                self.assertFalse(settlement.won)
                self.assertFalse(settlement.lost)

    def test_loss_aliases_are_lost(self) -> None:
        for result in ("lose", "lost", "LOOSE"):
            with self.subTest(result=result):
                settlement = Settlement(
                    option_id=1,
                    result=result,
                    profit=0.0,
                    amount=1.0,
                    open_price=185.0,
                    expiration_value=184.6,
                )
                self.assertAlmostEqual(-1.0, settlement.net)
                self.assertTrue(settlement.lost)


class JournalTest(unittest.TestCase):
    def test_records_and_reads_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            journal = OrderJournal(Path(tmp) / "orders.jsonl")
            journal.record("intent", {"active_id": 2148, "stake": 1.0})
            journal.record("confirmed", {"option_id": 14538376663})
            last = journal.last_event("confirmed")
            lines = (Path(tmp) / "orders.jsonl").read_text(encoding="utf-8").splitlines()
        assert last is not None
        self.assertEqual(14538376663, last["option_id"])
        self.assertEqual(2, len(lines))
        self.assertEqual("intent", json.loads(lines[0])["event"])

    def test_missing_journal_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            journal = OrderJournal(Path(tmp) / "orders.jsonl")
            self.assertIsNone(journal.last_event("intent"))


class PayoutFloorTest(unittest.IsolatedAsyncioTestCase):
    async def test_below_floor_raises_before_send(self) -> None:
        client = IQClient()

        async def fake_balance(*, demo: bool = True, balance_id=None) -> Balance:
            return Balance(id=1, amount=10.0, currency="USD", type=4)

        client.balance = fake_balance
        client.last_price = lambda active_id, max_age=None: 100.0
        with self.assertRaises(PayoutBelowFloor):
            await client.buy(
                active_id=1,
                direction="call",
                stake=1.0,
                expiration_size=60,
                payout=70,
                min_payout=86,
            )

    async def test_above_floor_stops_before_the_bridge(self) -> None:
        client = IQClient()

        async def fake_balance(*, demo: bool = True, balance_id=None) -> Balance:
            return Balance(id=1, amount=10.0, currency="USD", type=4)

        client.balance = fake_balance
        client.last_price = lambda active_id, max_age=None: 100.0
        # Reaching the send path without a connected extension raises; the
        # floor check must not be the reason.
        from iqoption_api.errors import NotConnected

        with self.assertRaises(NotConnected):
            await client.buy(
                active_id=1,
                direction="call",
                stake=1.0,
                expiration_size=60,
                payout=86,
                min_payout=86,
            )


class PositionParseTest(unittest.TestCase):
    def test_external_id_is_the_option_id(self) -> None:
        frame = {
            "name": "positions",
            "msg": {
                "positions": [
                    {
                        "id": "hash-1",
                        "external_id": 14538729267,
                        "active_id": 2148,
                        "direction": "put",
                        "open_price": 180.0,
                        "current_price": 179.9,
                        "pnl": 0.1,
                        "expected_profit": 0.85,
                    }
                ]
            },
        }
        positions = protocol.parse_positions_frame(frame)
        self.assertEqual(1, len(positions))
        self.assertEqual(14538729267, positions[0].option_id)

    def test_nested_raw_event_is_parsed(self) -> None:
        frame = {
            "name": "positions",
            "msg": {
                "positions": [
                    {
                        "id": "hash-2",
                        "active_id": 2148,
                        "raw_event": {
                            "binary_options_option_changed1": {
                                "option_id": 777,
                                "direction": "call",
                                "value": 50.5,
                            }
                        },
                    }
                ]
            },
        }
        positions = protocol.parse_positions_frame(frame)
        self.assertEqual(1, len(positions))
        self.assertEqual(777, positions[0].option_id)
        self.assertAlmostEqual(50.5, positions[0].open_price)


if __name__ == "__main__":
    unittest.main()
