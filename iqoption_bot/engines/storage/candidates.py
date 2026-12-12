"""Candidate ledger wiring for the vendored event model."""

from __future__ import annotations

from pocket_core.signal.event_driven.ledger import CandidateLedger

from iqoption_bot.settings import Settings


def build_candidate_ledger(
    settings: Settings,
    *,
    run_id: str,
    settings_hash: str,
) -> CandidateLedger:
    return CandidateLedger(
        source="paper",
        run_id=run_id,
        root=settings.storage.ledger_root,
        settings_hash=settings_hash,
        assets=[settings.asset.pocket_asset],
    )
