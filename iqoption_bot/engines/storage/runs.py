"""Run directory and status files."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Mapping


def write_json(path: Path, payload: Mapping[str, Any], *, atomic: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n"
    if atomic:
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_bytes(rendered.encode("utf-8"))
        os.replace(temporary, path)
        return
    path.write_bytes(rendered.encode("utf-8"))


class RunStore:
    def __init__(self, root: Path, run_id: str) -> None:
        self.run_id = run_id
        self.run_dir = Path(root) / run_id
        self.run_dir.mkdir(parents=True, exist_ok=False)
        self.run_path = self.run_dir / "run.json"
        self.status_path = self.run_dir / "status.json"

    def write_run(self, payload: Mapping[str, Any]) -> None:
        write_json(self.run_path, payload)

    def update_status(self, payload: Mapping[str, Any]) -> None:
        write_json(self.status_path, payload, atomic=True)
