"""Tests for the IQ-owned pocket_core sync tool."""

from __future__ import annotations

import ast
import importlib
import json
import pkgutil
import shutil
import tempfile
import unittest
from pathlib import Path

from tools.sync_pocket import SyncError, main, sync

FILES = {
    "core/contracts.py": (
        "from utils.time_provider import now_utc\n\n"
        "class TickData:\n"
        "    pass\n"
    ),
    "utils/time_provider.py": "def now_utc():\n    return 0\n",
    "engines/data/candles.py": "class Candle:\n    pass\n",
    "engines/data/engine.py": (
        "from engines.data.candles import Candle\n"
        "from core.contracts import TickData\n\n"
        "class DataEngine:\n"
        "    pass\n"
    ),
    "engines/events/__init__.py": "from .bus import EventBus\n",
    "engines/events/bus.py": "class EventBus:\n    pass\n",
    "engines/signal/quality.py": "def normalize_quality(value):\n    return value\n",
    "engines/signal/event_driven/contract.py": "EVENT_EXPIRY_SECONDS = 60\n",
    "engines/signal/event_driven/trigger.py": (
        "from engines.signal.quality import normalize_quality\n"
        "from core.contracts import TickData\n"
        "from .contract import EVENT_EXPIRY_SECONDS\n\n"
        "class TriggerEngine:\n"
        "    pass\n"
    ),
    "engines/signal/event_driven/__init__.py": "from .trigger import TriggerEngine\n",
    "engines/risk/bust.py": (
        "def wilson_interval(wins, total, z=1.96):\n"
        "    return (0.0, 0.0)\n"
    ),
}

TARGETS = {
    "core/contracts.py": "pocket_core/contracts.py",
    "utils/time_provider.py": "pocket_core/utils/time_provider.py",
    "engines/data/candles.py": "pocket_core/data/candles.py",
    "engines/data/engine.py": "pocket_core/data/engine.py",
    "engines/events/__init__.py": "pocket_core/events/__init__.py",
    "engines/events/bus.py": "pocket_core/events/bus.py",
    "engines/signal/quality.py": "pocket_core/signal/quality.py",
    "engines/signal/event_driven/contract.py": (
        "pocket_core/signal/event_driven/contract.py"
    ),
    "engines/signal/event_driven/trigger.py": (
        "pocket_core/signal/event_driven/trigger.py"
    ),
    "engines/signal/event_driven/__init__.py": (
        "pocket_core/signal/event_driven/__init__.py"
    ),
    "engines/risk/bust.py": "pocket_core/risk/bust.py",
}

IMPORT_MAP = {
    "core": "pocket_core.contracts",
    "core.contracts": "pocket_core.contracts",
    "engines.data": "pocket_core.data",
    "engines.events": "pocket_core.events",
    "engines.risk": "pocket_core.risk",
    "engines.signal": "pocket_core.signal",
    "utils.time_provider": "pocket_core.utils.time_provider",
}

GENERATED_INITS = [
    "pocket_core/__init__.py",
    "pocket_core/data/__init__.py",
    "pocket_core/signal/__init__.py",
    "pocket_core/risk/__init__.py",
    "pocket_core/utils/__init__.py",
]


def _write(root: Path, relative: str, text: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _config(files=None, targets=None) -> dict:
    files = files if files is not None else FILES
    targets = targets if targets is not None else TARGETS
    return {
        "sync_schema_version": 1,
        "concepts_version": "test",
        "namespace": "pocket_core",
        "import_map": dict(IMPORT_MAP),
        "forbidden_imports": ["engines.logging", "runner", "tools", "scripts"],
        "runtime_dependencies": ["joblib"],
        "generated_inits": list(GENERATED_INITS),
        "files": [
            {"source": source, "target": targets[source], "sha256": ""}
            for source in files
        ],
    }


def _internal_imports(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            yield node.module
        elif isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name


class SyncPocketTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.source = self.root / "pocket"
        self.target = self.root / "iq"
        self.target.mkdir()
        for relative, text in FILES.items():
            _write(self.source, relative, text)
        self.config = _write(
            self.target,
            "tools/pocket_sync.json",
            json.dumps(_config(), indent=2) + "\n",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def refresh(self) -> int:
        return main(
            [
                "--source",
                str(self.source),
                "--target",
                str(self.target),
                "--config",
                str(self.config),
                "--refresh",
            ]
        )

    def run_sync(self, **kwargs) -> int:
        return sync(
            self.source,
            self.target,
            config_path=self.config,
            **kwargs,
        )

    def test_first_sync_rewrites_and_records_manifest(self) -> None:
        self.assertEqual(0, self.refresh())
        self.assertEqual(0, self.run_sync())

        contracts = (self.target / "pocket_core/contracts.py").read_text(encoding="utf-8")
        engine = (self.target / "pocket_core/data/engine.py").read_text(encoding="utf-8")
        trigger = (
            self.target / "pocket_core/signal/event_driven/trigger.py"
        ).read_text(encoding="utf-8")

        self.assertIn("from pocket_core.utils.time_provider import now_utc", contracts)
        self.assertIn("from pocket_core.data.candles import Candle", engine)
        self.assertIn("from pocket_core.contracts import TickData", engine)
        self.assertIn("from pocket_core.signal.quality import normalize_quality", trigger)
        self.assertIn("from pocket_core.contracts import TickData", trigger)

        for relative in GENERATED_INITS:
            self.assertEqual(
                "",
                (self.target / relative).read_text(encoding="utf-8"),
                relative,
            )

        manifest = json.loads(
            (self.target / "pocket_core/SYNC_MANIFEST.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual("test", manifest["concepts_version"])
        self.assertNotIn("source_repo", manifest)
        self.assertNotIn("synced_at", manifest)
        self.assertEqual([], manifest["conflicts"])
        self.assertTrue(manifest["files"]["pocket_core/contracts.py"]["target_sha256"])

        for path in (self.target / "pocket_core").rglob("*.py"):
            for module in _internal_imports(path):
                self.assertFalse(
                    module.startswith(
                        ("core", "engines", "utils", "runner", "tools", "scripts")
                    ),
                    f"{path} still imports {module}",
                )

    def test_check_writes_nothing(self) -> None:
        self.assertEqual(0, self.refresh())
        self.assertEqual(1, self.run_sync(check=True))
        self.assertFalse((self.target / "pocket_core").exists())

    def test_second_sync_is_idempotent(self) -> None:
        self.assertEqual(0, self.refresh())
        self.assertEqual(0, self.run_sync())
        before = {
            path.relative_to(self.target): path.read_bytes()
            for path in (self.target / "pocket_core").rglob("*")
            if path.is_file()
        }
        self.assertEqual(0, self.run_sync())
        after = {
            path.relative_to(self.target): path.read_bytes()
            for path in (self.target / "pocket_core").rglob("*")
            if path.is_file()
        }
        self.assertEqual(before, after)
        self.assertEqual(0, self.run_sync(check=True))

    def test_local_edit_conflicts_until_force(self) -> None:
        self.assertEqual(0, self.refresh())
        self.assertEqual(0, self.run_sync())
        target = self.target / "pocket_core/contracts.py"
        original = target.read_text(encoding="utf-8")
        target.write_text(original + "\n# local edit\n", encoding="utf-8")

        self.assertEqual(1, self.run_sync())
        self.assertTrue(target.read_text(encoding="utf-8").endswith("# local edit\n"))
        incoming = target.with_name("contracts.py.incoming")
        self.assertTrue(incoming.is_file())

        self.assertEqual(0, self.run_sync(force=True))
        self.assertFalse(target.read_text(encoding="utf-8").endswith("# local edit\n"))
        self.assertFalse(incoming.exists())

    def test_hash_mismatch_requires_refresh(self) -> None:
        self.assertEqual(0, self.refresh())
        _write(self.source, "core/contracts.py", FILES["core/contracts.py"] + "\n")

        with self.assertRaises(SyncError):
            self.run_sync()
        self.assertFalse((self.target / "pocket_core").exists())

        self.assertEqual(0, self.refresh())
        self.assertEqual(0, self.run_sync())

    def test_unsafe_target_path_fails(self) -> None:
        config = _config()
        config["files"][0]["target"] = "../outside.py"
        _write(
            self.target,
            "tools/pocket_sync.json",
            json.dumps(config, indent=2) + "\n",
        )
        self.assertEqual(0, self.refresh())
        with self.assertRaises(SyncError):
            self.run_sync()

    def test_missing_allowlist_dependency_fails(self) -> None:
        files = dict(FILES)
        files["engines/data/engine.py"] = (
            "from engines.data.missing import Missing\n"
            "from core.contracts import TickData\n"
        )
        for relative, text in files.items():
            _write(self.source, relative, text)
        config = _config(files=files)
        _write(
            self.target,
            "tools/pocket_sync.json",
            json.dumps(config, indent=2) + "\n",
        )
        self.assertEqual(0, self.refresh())
        with self.assertRaises(SyncError):
            self.run_sync()

    def test_unrewritten_import_fails(self) -> None:
        config = _config()
        config["import_map"].pop("engines.signal")
        _write(
            self.target,
            "tools/pocket_sync.json",
            json.dumps(config, indent=2) + "\n",
        )
        self.assertEqual(0, self.refresh())
        with self.assertRaises(SyncError):
            self.run_sync()


MODEL_METADATA = {
    "version": "v1",
    "artifact_schema_version": 3,
    "feature_schema_version": "5.0.0",
    "filter_feature_schema_version": "1.0.0",
    "fixed_expiry_seconds": 60,
    "assets": ["BTCUSD_otc"],
    "unknown_asset_policy": "all_zero_one_hot",
    "directional": {
        "dead_band": 0.02,
        "preprocessor": {"medians": {"f1": 0.0}},
    },
    "filter": {
        "threshold": 0.6,
        "preprocessor": {"medians": {"f2": 0.0}},
    },
    "feature_names": ["f1"],
    "filter_feature_names": ["f2"],
}

MODEL_ENTRY = {
    "asset": "BTCUSD_otc",
    "version": "v1",
    "source": "data/signal_models/BTCUSD_otc/v1",
    "target": "data/signal_models/BTCUSD_otc/v1",
    "manifest": "data/models/BTCUSD_otc/signal_model.json",
    "promotion_scope": "paper",
    "source_optional": True,
    "files": [
        {"name": "metadata.json", "sha256": ""},
        {"name": "directional_60s.joblib", "sha256": ""},
        {"name": "filter.joblib", "sha256": ""},
    ],
}


class ModelSyncTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.source = self.root / "pocket"
        self.target = self.root / "iq"
        self.target.mkdir()
        for relative, text in FILES.items():
            _write(self.source, relative, text)
        model_dir = self.source / "data/signal_models/BTCUSD_otc/v1"
        model_dir.mkdir(parents=True)
        (model_dir / "metadata.json").write_text(
            json.dumps(MODEL_METADATA, indent=2) + "\n",
            encoding="utf-8",
        )
        (model_dir / "directional_60s.joblib").write_bytes(b"directional")
        (model_dir / "filter.joblib").write_bytes(b"filter")
        (model_dir / "sessions").mkdir()
        (model_dir / "sessions" / "old.json").write_text("{}", encoding="utf-8")
        config = _config()
        config["models"] = [dict(MODEL_ENTRY)]
        self.config = _write(
            self.target,
            "tools/pocket_sync.json",
            json.dumps(config, indent=2) + "\n",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def refresh_models(self) -> int:
        return main(
            [
                "--source",
                str(self.source),
                "--target",
                str(self.target),
                "--config",
                str(self.config),
                "--refresh",
                "--models",
            ]
        )

    def sync_models(self, **kwargs) -> int:
        return sync(
            self.source,
            self.target,
            config_path=self.config,
            sync_core=False,
            sync_models=True,
            **kwargs,
        )

    def test_copies_model_files_and_generates_manifest(self) -> None:
        self.assertEqual(0, self.refresh_models())
        self.assertEqual(0, self.sync_models())

        target_dir = self.target / "data/signal_models/BTCUSD_otc/v1"
        self.assertEqual(b"directional", (target_dir / "directional_60s.joblib").read_bytes())
        self.assertEqual(b"filter", (target_dir / "filter.joblib").read_bytes())
        self.assertFalse((target_dir / "sessions").exists())
        manifest = json.loads(
            (self.target / "data/models/BTCUSD_otc/signal_model.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual("paper", manifest["promotion_scope"])
        self.assertFalse(manifest["promotion_eligible"])
        self.assertEqual("data/signal_models/BTCUSD_otc/v1", manifest["artifact_path"])
        target_manifest = json.loads(
            (self.target / "pocket_core/SYNC_MANIFEST.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertIn("BTCUSD_otc/v1", target_manifest["models"])
        self.assertEqual(0, self.sync_models(check=True))

    def test_missing_optional_source_verifies_vendored_copy(self) -> None:
        self.assertEqual(0, self.refresh_models())
        self.assertEqual(0, self.sync_models())
        shutil.rmtree(self.source / "data/signal_models/BTCUSD_otc/v1")

        self.assertEqual(0, self.sync_models(check=True))
        self.assertEqual(0, self.refresh_models())
        self.assertEqual(0, self.sync_models())

    def test_model_conflict_and_force(self) -> None:
        self.assertEqual(0, self.refresh_models())
        self.assertEqual(0, self.sync_models())
        target = self.target / "data/signal_models/BTCUSD_otc/v1/filter.joblib"
        target.write_bytes(b"local edit")

        self.assertEqual(1, self.sync_models())
        self.assertEqual(b"local edit", target.read_bytes())
        self.assertTrue(target.with_name("filter.joblib.incoming").is_file())

        self.assertEqual(0, self.sync_models(force=True))
        self.assertEqual(b"filter", target.read_bytes())
        self.assertFalse(target.with_name("filter.joblib.incoming").exists())

    def test_schema_mismatch_fails_refresh(self) -> None:
        metadata = dict(MODEL_METADATA)
        metadata["feature_schema_version"] = "4.0.0"
        _write(
            self.source,
            "data/signal_models/BTCUSD_otc/v1/metadata.json",
            json.dumps(metadata, indent=2) + "\n",
        )
        self.assertEqual(2, self.refresh_models())

    def test_unsafe_model_target_fails(self) -> None:
        config = json.loads(self.config.read_text(encoding="utf-8"))
        config["models"][0]["target"] = "data/../outside"
        self.config.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
        with self.assertRaises(SyncError):
            self.sync_models()


class VendoredTreeTest(unittest.TestCase):
    def test_committed_pocket_core_imports(self) -> None:
        import pocket_core

        for module in pkgutil.walk_packages(
            pocket_core.__path__,
            pocket_core.__name__ + ".",
        ):
            importlib.import_module(module.name)


if __name__ == "__main__":
    unittest.main()
