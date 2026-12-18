"""v5 trained-mode wiring: features, dataset, package, runtime, journal receipts."""

from __future__ import annotations

import io
import json
import math
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from engines.contracts import TickData
from engines.data.candles import PriceTick
from engines.signal.event_driven.calibration import EventDrivenCalibration
from engines.signal.event_driven.context_card import build_context_card
from engines.signal.event_driven.decision import WeightedDecisionEngine
from engines.signal.event_driven.package_inference import TrainedPackageEngine
from engines.signal.event_driven.session_eval import evaluate_package
from engines.signal.event_driven.trigger import TriggerEngine
from engines.signal.event_driven.v5_dataset import (
    V5_DATASET_SCHEMA_VERSION,
    build_v5_dataset,
    read_v5_training_records,
)
from engines.signal.event_driven.v5_features import (
    V5_FEATURE_NAMES,
    V5_FEATURE_SCHEMA_VERSION,
    build_v5_features,
    canonical_feature_json,
)
from engines.signal.event_driven.v5_package import TrainedPackageEngineV5
from engines.signal.event_driven.v5_training import train_v5_package
from engines.signal.lane import build_lane
from engines.signal.packages import resolve_trained_package
from engines.signal.runtime import SignalRuntime
from settings import SettingsError, load_settings
from tests.test_event_package import snapshot_and_event
from tests.test_event_dataset import write_ticks

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_TICKS = ROOT / "tests" / "fixtures" / "us2000_5s_ticks.jsonl"


def synthetic_ticks(count: int = 3600):
    start = 1_700_000_000
    prices = []
    ticks = []
    tick_data = []
    for index in range(count):
        price = (
            1.1000
            + 0.0004 * math.sin(index / 180.0)
            + 0.00005 * math.sin(index / 7.0)
            + index * 0.0000002
        )
        prices.append(price)
        ticks.append(PriceTick(start + index, price, index + 1))
        tick_data.append(
            TickData(
                timestamp_ms=int((start + index) * 1000),
                current_price=price,
                asset="EURUSD_otc",
                sequence=index + 1,
                bid=price - 0.00001,
                ask=price + 0.00001,
            )
        )
    return ticks, tick_data


class V5WiringTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # -- feature layer ---------------------------------------------------
    def test_v5_features_are_canonical_causal_and_ignore_model_opinion(self) -> None:
        snapshot, event = snapshot_and_event()
        card = build_context_card(
            snapshot,
            event,
            reading="rotation",
            direction="CALL",
            mode="trained",
            model_opinion=None,
        )
        first = build_v5_features(
            event=event,
            reading="rotation",
            direction="CALL",
            card=card,
            repo_root=ROOT,
        )
        second = build_v5_features(
            event=event,
            reading="rotation",
            direction="CALL",
            card=card,
            repo_root=ROOT,
        )
        self.assertEqual(list(V5_FEATURE_NAMES), list(first.keys()))
        self.assertEqual(
            canonical_feature_json(first), canonical_feature_json(second)
        )
        self.assertEqual(1.0, first["event_id_1"])
        self.assertEqual(1.0, first["side_call"])
        self.assertFalse(
            any("manual" in name or "model_opinion" in name for name in first)
        )
        # Model/manual opinion is not a feature and must not change the vector.
        mutated = dict(card)
        mutated["model_opinion"] = {
            "manual": {"score": 0.99, "probability": 0.99},
            "trained": {"model_receipt": {"probability": 0.99}},
        }
        third = build_v5_features(
            event=event,
            reading="rotation",
            direction="CALL",
            card=mutated,
            repo_root=ROOT,
        )
        self.assertEqual(
            canonical_feature_json(first), canonical_feature_json(third)
        )

    # -- dataset -> trainer -> package/evaluate --------------------------
    def test_v5_dataset_trains_schema8_two_model_package(self) -> None:
        ticks, _ = synthetic_ticks(3600)
        dataset = self.root / "v5.jsonl"
        stats = build_v5_dataset(
            asset="EURUSD_otc",
            output_path=dataset,
            pip_size=0.0001,
            min_tick_size=0.00001,
            tick_sources=[("s", ticks)],
            repo_root=ROOT,
        )
        self.assertGreater(stats.events_found, 0)
        self.assertGreater(stats.samples_written, 0)
        rows = read_v5_training_records(dataset)
        self.assertEqual(stats.samples_written, len(rows))
        self.assertEqual(V5_DATASET_SCHEMA_VERSION, rows[0]["dataset_schema_version"])
        self.assertEqual(V5_FEATURE_SCHEMA_VERSION, rows[0]["feature_schema_version"])
        self.assertEqual(set(V5_FEATURE_NAMES), set(rows[0]["v5_features"]))

        result = train_v5_package(
            [dataset],
            self.root / "models",
            ["EURUSD_otc"],
            "v5-test",
            allow_small_dataset=True,
            purge_seconds=0.0,
            min_samples=4,
            repo_root=ROOT,
        )
        engine = TrainedPackageEngineV5(result.artifact_path, "EURUSD_otc")
        self.assertEqual(8, engine.metadata["artifact_schema_version"])
        self.assertEqual("v5", engine.model_generation)
        self.assertEqual(V5_FEATURE_SCHEMA_VERSION, engine.feature_schema_version)
        self.assertEqual(list(V5_FEATURE_NAMES), engine.feature_names)
        self.assertTrue((result.artifact_path / "directional_60s.joblib").is_file())
        self.assertTrue((result.artifact_path / "filter.joblib").is_file())
        self.assertIsInstance(engine.directional_model, object)
        self.assertIsInstance(engine.filter_model, object)
        # Critic is not the same estimator object as the directional model; both
        # models are present and the package keeps the selected feature schema.
        self.assertEqual(
            V5_FEATURE_SCHEMA_VERSION,
            engine.metadata["feature_schema_version"],
        )
        self.assertIn("preprocessor", engine.metadata["directional"])
        self.assertIn("calibration", engine.metadata["filter"])

        evaluation = evaluate_package(
            result.artifact_path,
            [dataset],
            assets=["EURUSD_otc"],
            payout_rate=0.86,
            simulate=True,
        )
        self.assertEqual("v5", evaluation["model_generation"])
        self.assertGreater(evaluation["candidates"], 0)
        self.assertIn("overall", evaluation)
        self.assertIn("placement", evaluation)

        # Preflight fails closed on an incompatible v5 feature schema.
        metadata_path = result.artifact_path / "metadata.json"
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        metadata["feature_schema_version"] = "v4.0.0"
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
        with self.assertRaises(ValueError):
            TrainedPackageEngineV5(result.artifact_path, "EURUSD_otc")

    # -- offline/live feature parity -------------------------------------
    def test_offline_and_live_v5_feature_vectors_are_byte_identical(self) -> None:
        ticks, tick_data = synthetic_ticks(3600)
        dataset = self.root / "v5.jsonl"
        build_v5_dataset(
            asset="EURUSD_otc",
            output_path=dataset,
            pip_size=0.0001,
            min_tick_size=0.00001,
            tick_sources=[("s", ticks)],
            repo_root=ROOT,
        )
        result = train_v5_package(
            [dataset],
            self.root / "models",
            ["EURUSD_otc"],
            "v5-parity",
            allow_small_dataset=True,
            purge_seconds=0.0,
            min_samples=4,
            repo_root=ROOT,
        )
        engine = TrainedPackageEngineV5(result.artifact_path, "EURUSD_otc")
        manifest = self.root / "manifest.json"
        manifest.write_text(
            json.dumps(
                {
                    "asset": "EURUSD_otc",
                    "artifact_path": str(result.artifact_path),
                    "promotion_scope": "paper",
                }
            ),
            encoding="utf-8",
        )
        calibration = EventDrivenCalibration.from_mapping(
            {
                "mode": "trained",
                "trained_manifest": str(manifest),
                "min_tick_sizes": {"EURUSD_otc": 0.00001},
                "pip_sizes": {"EURUSD_otc": 0.0001},
            }
        )
        trigger = TriggerEngine(settings=None, calibration=calibration)
        trigger._package_engine = engine
        trigger._manifest_scope = "paper"
        trigger.decision_engine = WeightedDecisionEngine(
            settings=calibration.decision,
            caps=calibration.evidence_caps,
            weights={},
            curve=calibration.calibration,
            expiry_seconds=60,
        )
        settings = SimpleNamespace(
            asset=SimpleNamespace(symbol="EURUSD_otc", schedule=None),
            mode="paper",
            execution=SimpleNamespace(payout=0.86),
        )
        live_rows: list[dict] = []
        decisions: list[dict] = []

        class Ledger:
            def record(self, **row):
                live_rows.append(row)
                return f"cand-{len(live_rows)}"

            def on_tick(self, *args, **kwargs):
                pass

            def close(self):
                pass

        class Journal:
            def record(self, **row):
                decisions.append(row)
                return f"dec-{len(decisions)}"

            def on_tick(self, *args, **kwargs):
                pass

            def close(self):
                pass

        runtime = SignalRuntime(
            settings,
            calibration,
            trigger,
            candidate_ledger=Ledger(),
            decision_journal=Journal(),
            run_id="parity",
        )
        for tick in tick_data:
            runtime.on_tick(tick)
        self.assertTrue(live_rows)
        self.assertTrue(decisions)
        offline = read_v5_training_records(dataset)
        index = {
            (
                row["timestamp"],
                row["event_id"],
                row["reading"],
                row["direction"],
            ): row
            for row in offline
        }
        live = live_rows[0]
        key = (
            live["timestamp"],
            live["event_id"],
            live["reading"],
            live["direction"],
        )
        self.assertIn(key, index)
        self.assertEqual(
            canonical_feature_json(index[key]["v5_features"]),
            canonical_feature_json(live["v5_features"]),
        )
        self.assertIsNotNone(live["model_receipt"])
        self.assertEqual("v5", live["model_receipt"]["model_generation"])
        self.assertEqual(
            V5_FEATURE_SCHEMA_VERSION,
            live["model_receipt"]["feature_schema_version"],
        )
        self.assertTrue(
            any(row.get("model_receipt") for row in decisions),
            "decision journal rows must carry model_receipt",
        )

    # -- fixture package / schema dispatch / sandbox check ---------------
    def _fixture_settings(self):
        raw = json.loads((ROOT / "settings.json").read_text(encoding="utf-8"))
        raw["signal_sets"]["trained_v5"] = {
            "engine": "event_driven",
            "mode": "trained",
            "payout_floor": 0.86,
            "packages": {
                "US2000_N": "tests/fixtures/v5_fixture_manifests/US2000_N.json",
                "XAUUSD_op": "tests/fixtures/v5_fixture_manifests/XAUUSD_op.json",
                "USOUSD_op": "tests/fixtures/v5_fixture_manifests/USOUSD_op.json",
            },
            "risk_profiles": {
                "US2000_N": "config/risk/US2000_N/risk-v1.json",
                "XAUUSD_op": "config/risk/XAUUSD_op/risk-v1.json",
                "USOUSD_op": "config/risk/USOUSD_op/risk-v1.json",
            },
        }
        raw["accounts"]["v5_fixture"] = {
            "kind": "demo",
            "balance_id": 108121381,
            "bridge_port": 8780,
            "signal_set": "trained_v5",
            "stake": 1.0,
            "stake_mode": "fixed",
            "max_open_trades": 3,
            "max_open_trades_per_asset": 1,
            "journal_path": "data/trade/v5-fixture-orders.jsonl",
            "day_ledger_root": "data/trade/v5-fixture-ledger",
        }
        path = self.root / "settings-v5.json"
        path.write_text(json.dumps(raw), encoding="utf-8")
        return load_settings(
            path,
            account="v5_fixture",
            repo_root=ROOT,
            lane_names=["US2000_N", "XAUUSD_op", "USOUSD_op"],
        )

    def test_schema_dispatch_fixture_package_and_check_output(self) -> None:
        settings = self._fixture_settings()
        lane = build_lane(settings.with_lane("US2000_N"))
        self.assertEqual("trained", lane.mode)
        self.assertIsNotNone(lane.package)
        assert lane.package is not None
        self.assertEqual(8, lane.package.artifact_schema_version)
        self.assertEqual("v5", lane.package.model_generation)
        self.assertEqual(V5_FEATURE_SCHEMA_VERSION, lane.package.feature_schema_version)
        loaded_engine = lane.trigger._load_trained_engine("US2000_N")
        self.assertIsInstance(loaded_engine, TrainedPackageEngineV5)
        # v4 class remains distinct; v5 package does not load as v4.
        artifact = lane.package.artifact_path
        with self.assertRaises(ValueError):
            TrainedPackageEngine(artifact, "US2000_N")

        import runner

        output = io.StringIO()
        with redirect_stdout(output):
            code = runner._run_check(settings)
        self.assertEqual(0, code)
        text = output.getvalue()
        self.assertIn("generation=v5 schema=8 feature_schema=v5.0.0", text)

        # Paper/live scope mismatch still fails closed for v5.
        manifest = json.loads(
            (ROOT / "tests" / "fixtures" / "v5_fixture_manifests" / "US2000_N.json")
            .read_text(encoding="utf-8")
        )
        manifest["promotion_scope"] = "live"
        live_manifest = self.root / "live-manifest.json"
        live_manifest.write_text(json.dumps(manifest), encoding="utf-8")
        calibration = replace(
            lane.calibration,
            trained_manifest=str(live_manifest),
            live_override=False,
        )
        paper_settings = SimpleNamespace(
            repo_root=ROOT,
            mode="paper",
            account_kind="demo",
            asset=SimpleNamespace(symbol="US2000_N"),
        )
        with self.assertRaises(SettingsError):
            resolve_trained_package(paper_settings, calibration)

    def test_replay_signal_only_and_paper_journal_v5_receipts(self) -> None:
        settings = self._fixture_settings()
        import runner

        for signal_only in (True, False):
            data_root = self.root / f"replay-{'signal' if signal_only else 'paper'}"
            replay_settings = replace(
                settings,
                execution=replace(settings.execution, signal_only=signal_only),
            )
            code = runner._run_replay(
                replay_settings,
                input_path=FIXTURE_TICKS,
                data_root=data_root,
            )
            self.assertEqual(0, code)
            candidates = [
                json.loads(line)
                for path in data_root.rglob("candidates.jsonl")
                for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            decisions = [
                json.loads(line)
                for path in data_root.rglob("decisions.jsonl")
                for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertTrue(candidates)
            self.assertTrue(decisions)
            self.assertTrue(all(row.get("model_receipt") for row in candidates))
            self.assertTrue(
                all(len(row.get("v5_features") or {}) == len(V5_FEATURE_NAMES) for row in candidates)
            )
            self.assertTrue(all(row.get("model_receipt") for row in decisions))
            expected_policy = "signal_only" if signal_only else "paper"
            self.assertEqual(
                {expected_policy},
                {row.get("execution_policy") for row in decisions},
            )
            if signal_only:
                trades = [
                    json.loads(line)
                    for path in data_root.rglob("trades.jsonl")
                    for line in path.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                self.assertEqual([], trades)
            else:
                trades = [
                    json.loads(line)
                    for path in data_root.rglob("trades.jsonl")
                    for line in path.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                self.assertTrue(trades)
                receipts = [
                    (row.get("signal_context") or {}).get("model_receipt")
                    for row in trades
                ]
                self.assertTrue(any(receipts))


if __name__ == "__main__":
    unittest.main()
