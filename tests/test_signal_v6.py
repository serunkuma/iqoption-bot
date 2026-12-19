"""Signal Engine v6 tests: manual parity, trained package, and runtime."""

from __future__ import annotations

import asyncio
import io
import json
import random
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import runner
from engines.contracts import RuntimeState, TickData
from engines.signal.event_driven.playbook_v4 import load_bundle
from engines.signal.lane import build_lane
from engines.signal.price_v4 import PriceV4Calibration
from engines.signal.v6.adapters.playbook_v4 import PlaybookV4Adapter
from engines.signal.v6.features import (
    feature_dict_for_candidate,
    feature_names_for_families,
)
from engines.signal.v6.package import (
    load_v6_trained_package,
    verify_v6_trained_package,
)
from engines.signal.v6.training import (
    evaluate_v6_package_rows,
    train_v6_package,
)
from settings import SettingsError, load_settings
from tests.test_execution_blitz import FakeBrokerClient, make_order, make_settlement
from tests.test_price_v4_runtime import (
    FakeFeedAxy,
    _payload,
    _ticks,
)

ROOT = Path(__file__).resolve().parents[1]
V4_BUNDLE = str((ROOT / "config" / "playbooks" / "v4").resolve())


def _write_settings(
    root: Path,
    *,
    engine: str = "signal_v6",
    mode: str = "manual",
    kind: str = "demo",
    allow_watch: bool = True,
    enabled_families: list[str] | None = None,
    packages: dict[str, str] | None = None,
    account_name: str = "demo",
    live_pilot_accounts: list[str] | None = None,
    stake: float = 1.0,
    stake_mode: str = "fixed",
    dynamic_stake: dict | None = None,
    with_playbook: bool = False,
) -> Path:
    payload = _payload(
        root,
        kind=kind,
        allow_watch=allow_watch,
        enabled_families=enabled_families,
    )
    payload["accounts"] = {account_name: payload["accounts"].pop("demo")}
    account = payload["accounts"][account_name]
    account["stake"] = float(stake)
    account["stake_mode"] = str(stake_mode)
    if dynamic_stake is not None:
        account["dynamic_stake"] = dict(dynamic_stake)
    if with_playbook:
        payload["playbook"] = {
            "enabled": True,
            "version": "v2",
            "mode": "shadow",
            "policy_path": str(
                (ROOT / "config" / "playbooks" / "matcher-policy.json").resolve()
            ),
        }
    signal = {
        "engine": engine,
        "mode": mode,
        "payout_floor": 0.84,
        "playbook_bundle": V4_BUNDLE,
        "allow_watch_families": allow_watch,
        "enabled_families": enabled_families or [],
        "disabled_families": [],
    }
    if live_pilot_accounts is not None:
        signal["live_pilot_accounts"] = list(live_pilot_accounts)
    if engine == "signal_v6" and mode == "trained":
        signal["packages"] = packages or {}
    price_set = {
        "engine": "price_v4",
        "mode": "v4",
        "payout_floor": 0.84,
        "playbook_bundle": V4_BUNDLE,
        "allow_watch_families": allow_watch,
        "enabled_families": enabled_families or [],
        "disabled_families": [],
    }
    if engine == "price_v4":
        payload["signal_sets"] = {"price_v4": price_set}
        account["signal_set"] = "price_v4"
    else:
        payload["signal_sets"] = {"price_v4": price_set, "signal_v6": signal}
        account["signal_set"] = "signal_v6"
    path = root / "settings.json"
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def _make_package_payload(
    *,
    bundle_dir: str = V4_BUNDLE,
    intercept: float = 2.0,
    min_probability: float = 0.5,
) -> dict:
    bundle = load_bundle(bundle_dir)
    adapter = PlaybookV4Adapter(bundle_dir, "AXY", allow_watch_families=True)
    family_ids = list(adapter.family_ids)
    feature_names = feature_names_for_families(family_ids)
    manifest = bundle["manifest"]
    return {
        "schema_version": "9.0.0",
        "package_format": "signal_v6_trained",
        "engine": "signal_v6",
        "mode": "trained",
        "package_id": "v6-trained:AXY:test",
        "asset": "AXY",
        "feature_schema_version": "signal_v6_trained.1.0.0",
        "feature_names": feature_names,
        "family_ids": family_ids,
        "medians": {name: 0.0 for name in feature_names},
        "model": {
            "type": "logistic_regression",
            "mean": [0.0 for _ in feature_names],
            "scale": [1.0 for _ in feature_names],
            "coefficients": [0.0 for _ in feature_names],
            "intercept": float(intercept),
        },
        "admission": {
            "min_probability": float(min_probability),
            "payout_rate": 0.85,
        },
        "playbook_bundle": {
            "bundle_id": manifest["bundle_id"],
            "schema_version": manifest["schema_version"],
            "files": dict(manifest["files"]),
        },
        "evidence_status": "insufficient_validation",
        "production_ready": False,
        "promotion_scope": "paper",
    }


class SignalV6ManualTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp_main = tempfile.TemporaryDirectory()
        self._tmp_v6 = tempfile.TemporaryDirectory()
        self.root_main = Path(self._tmp_main.name)
        self.root_v6 = Path(self._tmp_v6.name)

    def tearDown(self) -> None:
        self._tmp_main.cleanup()
        self._tmp_v6.cleanup()

    def _lane(self, root: Path, engine: str):
        path = _write_settings(root, engine=engine, mode="manual")
        settings = load_settings(path, account="demo", repo_root=root)
        settings.validate_for_mode()
        return build_lane(settings), settings

    def test_manual_parity_with_price_v4(self) -> None:
        lane_main, _ = self._lane(self.root_main, "price_v4")
        lane_v6, _ = self._lane(self.root_v6, "signal_v6")
        self.assertIsInstance(lane_v6.calibration, object)
        self.assertEqual("signal_v6", lane_v6.engine)
        self.assertEqual("manual", lane_v6.mode)
        self.assertEqual(lane_main.trigger.last_family_ids, lane_v6.trigger.last_family_ids)
        state_main = RuntimeState(
            asset="AXY", is_running=True, run_id="parity-main", run_source="demo", payout_rate=0.85
        )
        state_v6 = RuntimeState(
            asset="AXY", is_running=True, run_id="parity-v6", run_source="demo", payout_rate=0.85
        )
        signals_main = []
        signals_v6 = []
        for tick in _ticks(450):
            lane_main.trigger.update_from_context(tick, state_main)
            got_main = lane_main.trigger.generate_signal(tick=tick, state=state_main)
            lane_v6.trigger.update_from_context(tick, state_v6)
            got_v6 = lane_v6.trigger.generate_signal(tick=tick, state=state_v6)
            if got_main is not None:
                signals_main.append(got_main)
            if got_v6 is not None:
                signals_v6.append(got_v6)
        self.assertEqual(len(signals_main), 1)
        self.assertEqual(len(signals_v6), 1)
        a, b = signals_main[0], signals_v6[0]
        self.assertEqual(a.direction, b.direction)
        self.assertEqual(a.setup_type, b.setup_type)
        self.assertEqual(a.timestamp, b.timestamp)
        self.assertEqual(a.probability, b.probability)
        self.assertEqual(a.duration_seconds, b.duration_seconds)
        self.assertEqual(a.trigger_context, b.trigger_context)
        self.assertEqual(
            lane_main.trigger.warmup_payload(), lane_v6.trigger.warmup_payload()
        )
        v4a = a.context_snapshot["v4"]
        v4b = b.context_snapshot["v4"]
        for key in (
            "bundle_id",
            "family_id",
            "family_status",
            "score",
            "max_score",
            "probability",
            "expected_value",
            "band_id",
            "band_cap",
            "setup_value",
            "features",
        ):
            self.assertEqual(v4a.get(key), v4b.get(key), key)
        self.assertEqual("signal_v6", b.context_snapshot["engine"])
        self.assertEqual("manual", b.context_snapshot["mode"])
        self.assertEqual("manual", b.context_snapshot["model_receipt"]["mode"])
        self.assertEqual("manual_v4", b.context_snapshot["model_receipt"]["decision_head"])

    async def test_demo_runner_places_v6_manual_order_and_records_context(self) -> None:
        path = _write_settings(
            self.root_v6,
            engine="signal_v6",
            mode="manual",
            enabled_families=["v4-axy-fresh-overbought-fade"],
        )
        settings = load_settings(path, account="demo", repo_root=self.root_v6)
        client = FakeBrokerClient(order=make_order(), settlement=make_settlement())
        with mock.patch.object(runner, "_build_client", return_value=client):
            with mock.patch.object(runner, "BridgeFeed", FakeFeedAxy):
                code = await runner._run_paper_async(settings, include_ticks=False)
        self.assertEqual(0, code)
        self.assertEqual(1, len(client.buy_calls))
        self.assertTrue(client.buy_calls[0]["demo"])
        run_dir = sorted((self.root_v6 / "data" / "runs").iterdir())[0]
        payload = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual("signal_v6", payload["signal"]["engine"])
        self.assertEqual("manual", payload["signal"]["mode"])
        rows = [
            json.loads(line)
            for line in (run_dir / "trades.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        opens = [row for row in rows if row.get("event") == "open"]
        self.assertEqual(1, len(opens))
        context = opens[0]["signal_context"]
        self.assertEqual("signal_v6", context["engine"])
        self.assertEqual("manual", context["mode"])
        self.assertEqual("v4-axy-fresh-overbought-fade", context["v4"]["family_id"])

    def test_live_rejects_watch_opt_in_and_manual_bundle_validation(self) -> None:
        live_root = self.root_main / "live"
        live_root.mkdir()
        path = _write_settings(live_root, engine="signal_v6", mode="manual", kind="live", allow_watch=True)
        settings = load_settings(path, account="demo", repo_root=live_root)
        with self.assertRaises(SettingsError):
            settings.validate_for_mode()
        with self.assertRaises(SettingsError):
            build_lane(settings)

        # Unknown family fails closed.
        bad_root = self.root_main / "bad"
        bad_root.mkdir()
        bad = _write_settings(
            bad_root,
            engine="signal_v6",
            mode="manual",
            enabled_families=["not-a-family"],
        )
        settings_bad = load_settings(bad, account="demo", repo_root=bad_root)
        with self.assertRaises(SettingsError):
            build_lane(settings_bad)

        # Live accounts also fail closed on the current insufficient v4 bundle
        # even when watch-family opt-in is disabled.
        insufficient_root = self.root_main / "live-insufficient"
        insufficient_root.mkdir()
        insufficient = _write_settings(
            insufficient_root,
            engine="signal_v6",
            mode="manual",
            kind="live",
            allow_watch=False,
        )
        settings_insufficient = load_settings(
            insufficient, account="demo", repo_root=insufficient_root
        )
        settings_insufficient.validate_for_mode()
        with self.assertRaises(SettingsError):
            build_lane(settings_insufficient)


class SignalV6TrainedTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_native_v6_package_train_verify_and_evaluate(self) -> None:
        bundle_dir = Path(V4_BUNDLE)
        bundle = load_bundle(bundle_dir)
        adapter = PlaybookV4Adapter(bundle_dir, "AXY", allow_watch_families=True)
        family_ids = list(adapter.family_ids)
        family_id = family_ids[0]
        rng = random.Random(7)
        feature_names = feature_names_for_families(family_ids)
        rows = []
        for index in range(90):
            win = index % 2 == 0
            split = "discovery" if index < 60 else "validation_live"
            day = "2026-12-14" if index < 60 else "2026-12-17"
            price_features = {
                name: (0.11 if win else -0.11) + rng.random() * 0.01
                for name in feature_names
                if not name.startswith("playbook_") and not name.startswith("family::")
            }
            pe = {
                "score": 2,
                "max_score": 3,
                "probability": 0.6,
                "expected_value": 0.1,
            }
            vector = feature_dict_for_candidate(
                price_features, pe, family_id, family_ids
            )
            rows.append(
                {
                    "asset": "AXY",
                    "family_id": family_id,
                    "side": "PUT",
                    "session_day": day,
                    "provenance": "synthetic_5s" if index < 60 else "live",
                    "split": split,
                    "outcome": "win" if win else "loss",
                    "label_win": 1 if win else 0,
                    "net_return": 0.85 if win else -1.0,
                    "feature_vector": vector,
                }
            )
        out = self.root / "AXY-v6_trained.json"
        result = train_v6_package(
            asset="AXY",
            rows=rows,
            bundle=bundle,
            bundle_dir=bundle_dir,
            output_path=out,
            write=True,
            promotion_scope="paper",
        )
        self.assertTrue(out.is_file())
        self.assertEqual("insufficient_validation", result["evidence_status"])
        self.assertFalse(result["production_ready"])
        verification = verify_v6_trained_package(
            out, expected_asset="AXY", bundle_dir=bundle_dir
        )
        self.assertTrue(verification["ok"], verification.get("issues"))
        package = load_v6_trained_package(
            out, expected_asset="AXY", bundle=bundle
        )
        evaluated = evaluate_v6_package_rows("AXY", rows, bundle, package)
        self.assertIn("discovery", evaluated["metrics"])
        self.assertIn("validation_live", evaluated["metrics"])
        # Wrong asset and tampered package fail closed.
        with self.assertRaises(ValueError):
            load_v6_trained_package(out, expected_asset="US2000_N", bundle=bundle)
        tampered = self.root / "tampered.json"
        data = json.loads(out.read_text(encoding="utf-8"))
        data["playbook_bundle"]["files"]["playbook.json"] = "0" * 64
        tampered.write_text(json.dumps(data), encoding="utf-8")
        self.assertFalse(
            verify_v6_trained_package(
                tampered, expected_asset="AXY", bundle_dir=bundle_dir
            )["ok"]
        )

    def test_live_trained_and_live_scope_fail_closed(self) -> None:
        bundle_dir = Path(V4_BUNDLE)
        bundle = load_bundle(bundle_dir)
        payload = _make_package_payload()
        live_scope_path = self.root / "live_scope.json"
        live_scope_path.write_text(
            json.dumps(dict(payload, promotion_scope="live"), indent=2),
            encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            load_v6_trained_package(
                live_scope_path, expected_asset="AXY", bundle=bundle
            )

        package_path = self.root / "paper_package.json"
        package_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        live_root = self.root / "live"
        live_root.mkdir()
        path = _write_settings(
            live_root,
            engine="signal_v6",
            mode="trained",
            kind="live",
            allow_watch=False,
            packages={"AXY": str(package_path)},
            enabled_families=["v4-axy-fresh-overbought-fade"],
        )
        settings = load_settings(path, account="demo", repo_root=live_root)
        settings.validate_for_mode()
        with self.assertRaises(SettingsError):
            build_lane(settings)

    def test_live_pilot_rejects_wrong_mode_and_scope(self) -> None:
        # live_pilot_accounts is only valid for trained signal_v6 watch sets.
        root = self.root / "bad-pilot"
        root.mkdir()
        path = _write_settings(
            root,
            engine="signal_v6",
            mode="manual",
            kind="live",
            allow_watch=True,
            account_name="tournament3",
            live_pilot_accounts=["tournament3"],
        )
        with self.assertRaises(SettingsError):
            load_settings(path, account="tournament3", repo_root=root)

        # A different live account not listed in live_pilot_accounts still
        # fails closed on the insufficient bundle/package.
        payload = _make_package_payload()
        package_path = self.root / "paper_package.json"
        package_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        scoped_root = self.root / "scoped"
        scoped_root.mkdir()
        scoped = _write_settings(
            scoped_root,
            engine="signal_v6",
            mode="trained",
            kind="live",
            allow_watch=True,
            account_name="tournament1",
            live_pilot_accounts=["tournament3"],
            packages={"AXY": str(package_path)},
            enabled_families=["v4-axy-fresh-overbought-fade"],
        )
        settings = load_settings(
            scoped, account="tournament1", repo_root=scoped_root
        )
        with self.assertRaises(SettingsError):
            settings.validate_for_mode()
        with self.assertRaises(SettingsError):
            build_lane(settings)

    async def test_live_pilot_and_dynamic_stake_runtime(self) -> None:
        payload = _make_package_payload()
        package_path = self.root / "AXY-v6_trained.json"
        package_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        root = self.root / "pilot"
        root.mkdir()
        path = _write_settings(
            root,
            engine="signal_v6",
            mode="trained",
            kind="live",
            allow_watch=True,
            account_name="tournament3",
            live_pilot_accounts=["tournament3"],
            packages={"AXY": str(package_path)},
            enabled_families=["v4-axy-fresh-overbought-fade"],
            stake=5.0,
            stake_mode="dynamic",
            dynamic_stake={
                "enabled": True,
                "max_multiplier": 2.0,
                "max_stake": 10.0,
                "max_stake_pct_balance": 0.0,
                "stake_step": 0.01,
            },
            with_playbook=True,
        )
        settings = load_settings(path, account="tournament3", repo_root=root)
        settings.validate_for_mode()
        lane = build_lane(settings)
        self.assertEqual("signal_v6", lane.engine)
        self.assertEqual("trained", lane.mode)
        calibration = lane.calibration
        self.assertTrue(calibration.live_pilot)
        self.assertFalse(calibration.production_ready)
        self.assertEqual("insufficient_validation", calibration.evidence_status)
        self.assertEqual("paper", calibration.trained_package_promotion_scope)
        self.assertEqual("dynamic", settings.execution.stake_mode)
        self.assertEqual(5.0, settings.execution.stake)
        self.assertEqual(10.0, settings.execution.dynamic_stake.max_stake)
        self.assertEqual(84, settings.execution.min_payout)

        out = io.StringIO()
        with redirect_stdout(out):
            code = runner._run_check(settings)
        self.assertEqual(0, code)
        check_text = out.getvalue()
        self.assertIn("stake_mode=dynamic", check_text)
        self.assertIn("dynamic_stake=on", check_text)
        self.assertIn("live_pilot=True", check_text)

        state = RuntimeState(
            asset="AXY",
            is_running=True,
            run_id="pilot-v6",
            run_source="live",
            payout_rate=0.85,
        )
        trigger = lane.trigger
        signal = None
        for tick in _ticks(450):
            trigger.update_from_context(tick, state)
            got = trigger.generate_signal(tick=tick, state=state)
            if got is not None:
                signal = got
                break
        self.assertIsNotNone(signal)
        assert signal is not None
        context = signal.context_snapshot
        self.assertTrue(context["live_pilot"])
        decision = context["playbook_decision"]
        self.assertTrue(decision["eligible"])
        self.assertEqual("pass", decision["decision"])
        sizing = decision["sizing"]
        self.assertGreaterEqual(sizing["conviction"], 0.0)
        self.assertLessEqual(sizing["conviction"], 1.0)
        self.assertIn("band_cap", sizing)
        self.assertLessEqual(sizing["band_cap"], 2.0)

        paper_settings = load_settings(
            path, account="tournament3", repo_root=root, paper=True
        )
        client = FakeBrokerClient(order=make_order(), settlement=make_settlement())
        with mock.patch.object(runner, "_build_client", return_value=client):
            with mock.patch.object(runner, "BridgeFeed", FakeFeedAxy):
                code = await runner._run_paper_async(
                    paper_settings, include_ticks=False
                )
        self.assertEqual(0, code)
        run_dir = sorted((root / "data" / "runs").iterdir())[0]
        rows = [
            json.loads(line)
            for line in (run_dir / "trades.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
            if line.strip()
        ]
        opens = [row for row in rows if row.get("event") == "open"]
        self.assertEqual(1, len(opens))
        trade = opens[0]
        self.assertGreaterEqual(float(trade["stake"]), 5.0)
        self.assertLessEqual(float(trade["stake"]), 10.0)
        risk = trade["signal_context"]["risk_decision"]
        self.assertEqual("dynamic", risk["stake_mode"])
        self.assertEqual("dynamic_pass", risk["reason"])
        self.assertEqual(5.0, risk["base_stake"])
        self.assertLessEqual(float(risk["stake"]), 10.0)
        self.assertTrue(trade["signal_context"]["live_pilot"])
        self.assertIn("playbook_decision", trade["signal_context"])
        self.assertIn("sizing", trade["signal_context"]["signal_v6"])

    async def test_trained_engine_emits_signal_and_fails_closed(self) -> None:
        bundle_dir = Path(V4_BUNDLE)
        bundle = load_bundle(bundle_dir)
        payload = _make_package_payload()
        package_path = self.root / "AXY-v6_trained.json"
        package_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        path = _write_settings(
            self.root,
            engine="signal_v6",
            mode="trained",
            packages={"AXY": str(package_path)},
            enabled_families=["v4-axy-fresh-overbought-fade"],
        )
        settings = load_settings(path, account="demo", repo_root=self.root)
        settings.validate_for_mode()
        lane = build_lane(settings)
        trigger = lane.trigger
        self.assertEqual("signal_v6", lane.engine)
        self.assertEqual("trained", lane.mode)
        self.assertEqual(("v4-axy-fresh-overbought-fade",), trigger.last_family_ids)
        state = RuntimeState(
            asset="AXY",
            is_running=True,
            run_id="trained-v6",
            run_source="demo",
            payout_rate=0.85,
        )
        signal = None
        for tick in _ticks(450):
            trigger.update_from_context(tick, state)
            got = trigger.generate_signal(tick=tick, state=state)
            if got is not None:
                signal = got
                break
        self.assertIsNotNone(signal)
        assert signal is not None
        self.assertEqual("V6_v4-axy-fresh-overbought-fade", signal.setup_type)
        context = signal.context_snapshot
        self.assertEqual("signal_v6", context["engine"])
        self.assertEqual("trained", context["mode"])
        self.assertEqual("trained_v6", context["model_receipt"]["decision_head"])
        self.assertEqual("v6-trained:AXY:test", context["model_receipt"]["package_id"])
        self.assertGreater(context["model_receipt"]["probability"], 0.8)
        self.assertAlmostEqual(signal.probability, context["model_receipt"]["probability"])
        self.assertEqual("allow", context["signal_v6"]["decision"]["admission"])

        client = FakeBrokerClient(order=make_order(), settlement=make_settlement())
        with mock.patch.object(runner, "_build_client", return_value=client):
            with mock.patch.object(runner, "BridgeFeed", FakeFeedAxy):
                code = await runner._run_paper_async(settings, include_ticks=False)
        self.assertEqual(0, code)
        self.assertEqual(1, len(client.buy_calls))

        # Package/bundle mismatch fails closed at build.
        bad = dict(payload)
        bad["playbook_bundle"] = dict(
            payload["playbook_bundle"], files={"playbook.json": "0" * 64}
        )
        bad_path = self.root / "bad_package.json"
        bad_path.write_text(json.dumps(bad), encoding="utf-8")
        bad_root = self.root / "bad"
        bad_root.mkdir()
        bad_settings = _write_settings(
            bad_root,
            engine="signal_v6",
            mode="trained",
            packages={"AXY": str(bad_path)},
            enabled_families=["v4-axy-fresh-overbought-fade"],
        )
        settings_bad = load_settings(bad_settings, account="demo", repo_root=bad_root)
        with self.assertRaises(SettingsError):
            build_lane(settings_bad)


if __name__ == "__main__":
    unittest.main()
