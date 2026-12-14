"""Candidate ledger wiring for the selected signal engine."""

from __future__ import annotations

from typing import Optional, Sequence

from engines.signal.event_driven.ledger import CandidateLedger

from settings import Settings


def build_candidate_ledger(
    settings: Settings,
    *,
    run_id: str,
    settings_hash: str,
    feature_schema_version: str,
    assets: Optional[Sequence[str]] = None,
) -> CandidateLedger:
    return CandidateLedger(
        source=settings.mode,
        run_id=run_id,
        root=settings.storage.ledger_root,
        settings_hash=settings_hash,
        assets=list(assets) if assets else [settings.asset.symbol],
        feature_schema_version=feature_schema_version,
    )
