"""Run provenance and report finalisation helpers."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Dict, Mapping

from engines.reporting.run_report import (
    REPORT_SCHEMA_VERSION,
    build_report,
    write_report,
)
from engines.storage.runs import RunStore


def code_commit(repo_root: Path | str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            capture_output=True,
            check=False,
            text=True,
        )
    except OSError:
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def finalize_report(
    settings: Any,
    run_store: RunStore,
    run_payload: Dict[str, Any],
    *,
    run_id: str,
    broker_journal: Path | None = None,
    ledger_dir: Path | None = None,
    shutdown_reason: str | None = None,
) -> Dict[str, str]:
    """Write the run report and stamp the run with its paths and schema."""
    report = build_report(
        run_store.run_dir,
        broker_journal=broker_journal,
        ledger_dir=ledger_dir,
        shutdown_reason=shutdown_reason,
    )
    paths = write_report(
        run_store.run_dir,
        report,
        markdown=settings.reporting.markdown,
        html_report=settings.reporting.html,
    )
    run_payload["report"] = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "paths": paths,
    }
    return paths


__all__ = ["REPORT_SCHEMA_VERSION", "code_commit", "finalize_report"]
