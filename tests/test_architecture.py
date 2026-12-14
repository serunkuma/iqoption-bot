"""Architecture boundary checks.

These tests protect the layering the runtime depends on. They read source, not
modules, so a forbidden import fails even if it is never executed.
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

FORBIDDEN: dict[str, tuple[str, ...]] = {
    "engines/data": (
        "engines.signal",
        "engines.execution",
        "engines.storage",
        "engines.reporting",
        "engines.telemetry",
        "engines.market",
        "iqoption_api",
        "runner",
        "tools",
    ),
    "engines/events": (
        "engines.signal",
        "engines.execution",
        "engines.storage",
        "engines.reporting",
        "engines.market",
        "iqoption_api",
        "runner",
        "tools",
    ),
    "engines/signal": (
        "engines.execution",
        "engines.storage",
        "engines.reporting",
        "engines.telemetry",
        "engines.market",
        "iqoption_api",
        "runner",
        "tools",
    ),
    "engines/execution": (
        "engines.signal",
        "engines.data",
        "engines.storage",
        "engines.reporting",
        "engines.telemetry",
        "engines.market",
        "runner",
        "tools",
    ),
    "engines/reporting": (
        "engines.signal",
        "engines.data",
        "engines.execution",
        "engines.market",
        "runner",
        "tools",
    ),
    "engines/storage": (
        "engines.execution",
        "engines.market",
        "runner",
        "tools",
    ),
}


def _modules(path: Path) -> list[str]:
    found: list[str] = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.append(node.module)
        elif isinstance(node, ast.Import):
            found.extend(alias.name for alias in node.names)
    return found


class ArchitectureTest(unittest.TestCase):
    def test_package_boundaries(self) -> None:
        violations: list[str] = []
        for prefix, forbidden in FORBIDDEN.items():
            base = ROOT / prefix
            for path in base.rglob("*.py"):
                if "__pycache__" in path.parts:
                    continue
                for module in _modules(path):
                    for blocked in forbidden:
                        if module == blocked or module.startswith(blocked + "."):
                            violations.append(
                                f"{path.relative_to(ROOT)} imports {module} "
                                f"(blocked in {prefix})"
                            )
        self.assertEqual([], sorted(violations))

    def test_runner_is_the_only_wiring_layer(self) -> None:
        for path in (ROOT / "engines").rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            for module in _modules(path):
                if module in ("runner", "tools") or module.startswith("tools."):
                    self.fail(f"{path.relative_to(ROOT)} imports {module}")


if __name__ == "__main__":
    unittest.main()
