"""Package scope resolution: paper and live fail closed on a mismatch."""

from __future__ import annotations

import dataclasses
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from engines.signal.event_driven.calibration import EventDrivenCalibration
from engines.signal.packages import resolve_trained_package
from settings import SettingsError


def fake_settings(root: Path, mode: str) -> SimpleNamespace:
    return SimpleNamespace(
        repo_root=root,
        mode=mode,
        asset=SimpleNamespace(symbol="US2000_N"),
    )


class PackageScopeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _manifest(self, scope: str) -> Path:
        path = self.root / "manifest.json"
        path.write_text(
            json.dumps(
                {
                    "engine": "event_driven",
                    "asset": "US2000_N",
                    "version": "v9",
                    "artifact_path": str(self.root / "missing"),
                    "promotion_scope": scope,
                }
            ),
            encoding="utf-8",
        )
        return path

    def _calibration(self, manifest: Path) -> EventDrivenCalibration:
        return dataclasses.replace(
            EventDrivenCalibration.load(),
            mode="trained",
            trained_manifest=str(manifest),
            live_override=False,
        )

    def test_live_refuses_a_paper_scoped_package(self) -> None:
        calibration = self._calibration(self._manifest("paper"))
        with self.assertRaises(SettingsError) as raised:
            resolve_trained_package(
                fake_settings(self.root, "live"), calibration
            )
        self.assertIn("promotion_scope", str(raised.exception))

    def test_paper_refuses_a_live_scoped_package(self) -> None:
        calibration = self._calibration(self._manifest("live"))
        with self.assertRaises(SettingsError) as raised:
            resolve_trained_package(
                fake_settings(self.root, "paper"), calibration
            )
        self.assertIn("promotion_scope", str(raised.exception))

    def test_matching_scope_reaches_the_artifact_check(self) -> None:
        calibration = self._calibration(self._manifest("live"))
        with self.assertRaises(SettingsError) as raised:
            resolve_trained_package(
                fake_settings(self.root, "live"), calibration
            )
        self.assertIn("missing", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
