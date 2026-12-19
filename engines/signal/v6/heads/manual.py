"""Manual decision head: deterministic playbook/scorecard evaluation."""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

from ..adapters.playbook_v4 import PlaybookV4Adapter


class ManualHead:
    """v4 playbook/scorecard manual head.

    Manual mode keeps the exact v4 deterministic admission behavior: setup,
    freshness, cooldown, schedule, scorecard calibration, EV band, and
    production-evidence gate.
    """

    head_id = "manual_v4"

    def __init__(self, adapter: PlaybookV4Adapter) -> None:
        self.adapter = adapter

    def evaluate(
        self,
        family_id: str,
        features: Mapping[str, Any],
        payout_rate: Optional[float],
        *,
        state: Mapping[str, Any],
        require_production_evidence: Optional[bool] = None,
    ) -> Dict[str, Any]:
        result = dict(
            self.adapter.evaluate_manual(
                family_id,
                features,
                payout_rate,
                state=state,
                require_production_evidence=require_production_evidence,
            )
        )
        result["decision_head"] = self.head_id
        return result


__all__ = ["ManualHead"]
