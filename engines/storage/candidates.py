"""Candidate ledger wiring for the selected signal engine."""

from __future__ import annotations

from engines.signal.event_driven.feature_schema import (
    FEATURE_SCHEMA_VERSION as EVENT_FEATURE_SCHEMA_VERSION,
)
from engines.signal.event_driven.ledger import CandidateLedger
from engines.signal.cycle_driven.features import (
    FEATURE_SCHEMA_VERSION as CYCLE_FEATURE_SCHEMA_VERSION,
)

from settings import Settings


def feature_schema_version(engine: str) -> str:
    if engine == "event_driven":
        return EVENT_FEATURE_SCHEMA_VERSION
    return CYCLE_FEATURE_SCHEMA_VERSION


def build_candidate_ledger(
    settings: Settings,
    *,
    run_id: str,
    settings_hash: str,
    feature_schema_version: str,
) -> CandidateLedger:
    return CandidateLedger(
        source=settings.mode,
        run_id=run_id,
        root=settings.storage.ledger_root,
        settings_hash=settings_hash,
        assets=[settings.asset.symbol],
        feature_schema_version=feature_schema_version,
    )
