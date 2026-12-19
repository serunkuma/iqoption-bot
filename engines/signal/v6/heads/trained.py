"""Trained decision head for native v6 trained packages on v4 candidates."""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional

from engines.signal.event_driven.playbook_v4 import (
    classify_ev_band,
    expected_value,
)

from ..adapters.playbook_v4 import PlaybookV4Adapter
from ..contracts import TRAINED_PACKAGE_SCHEMA_VERSION
from ..features import feature_dict_for_candidate
from ..package import SignalV6TrainedPackage


class TrainedHead:
    """Native v6 trained model head consuming v4 candidates/features."""

    head_id = "trained_v6"

    def __init__(
        self,
        adapter: PlaybookV4Adapter,
        package: SignalV6TrainedPackage,
    ) -> None:
        self.adapter = adapter
        self.package = package
        missing_families = [
            fid for fid in adapter.family_ids if fid not in package.family_ids
        ]
        if missing_families:
            raise ValueError(
                "v6 trained package does not cover enabled playbook families: "
                + ", ".join(missing_families)
            )
        package.verify_against_bundle(adapter.bundle)

    def evaluate(
        self,
        family_id: str,
        features: Mapping[str, Any],
        payout_rate: Optional[float],
        *,
        state: Mapping[str, Any],
        require_production_evidence: Optional[bool] = None,
    ) -> Dict[str, Any]:
        require = (
            self.adapter.require_production_evidence
            if require_production_evidence is None
            else bool(require_production_evidence)
        )
        precheck = self.adapter.precheck_trained(
            family_id, features, payout_rate, state=state
        )
        reasons: List[str] = list(precheck.get("reasons") or [])
        playbook = dict(precheck.get("playbook") or {})
        family = precheck.get("family") or {}
        side = str(precheck.get("side") or family.get("side") or "PUT").upper()
        if family_id not in self.package.family_ids:
            reasons.append("family_not_in_package")
        payout = payout_rate
        try:
            payout_value = float(payout) if payout is not None else None
        except (TypeError, ValueError):
            payout_value = None
        if payout_value is None or payout_value <= 0.0:
            reasons.append("payout_missing")
        if require:
            if (
                not self.package.production_ready
                or self.package.evidence_status != "holdout_positive"
            ):
                reasons.append("package_not_production_ready")
            if self.package.promotion_scope not in ("live",):
                reasons.append("package_scope_not_live")
        feature_map = feature_dict_for_candidate(
            features,
            {
                "score": playbook.get("score"),
                "max_score": playbook.get("max_score"),
                "probability": playbook.get("probability"),
                "expected_value": playbook.get("expected_value"),
            },
            family_id,
            self.package.family_ids,
        )
        probability = self.package.predict(feature_map)
        if probability < float(self.package.min_probability):
            reasons.append("model_min_probability_denied")
        ev = (
            expected_value(probability, payout_value)
            if payout_value is not None and payout_value > 0.0
            else None
        )
        band = (
            classify_ev_band(ev, self.adapter.bands)
            if ev is not None
            else {
                "id": "ev_unknown",
                "admission": "deny",
                "cap": 1.0,
                "min_expected_value": None,
            }
        )
        if ev is None or str(band.get("admission")) != "allow":
            reasons.append(f"ev_band_deny:{band.get('id')}")
        admission = "allow" if not reasons else "deny"
        setup = family.get("setup") or {}
        playbook.update(
            {
                "family_id": family_id,
                "family_status": family.get("status"),
                "setup_feature": setup.get("feature"),
                "setup_operator": setup.get("operator"),
                "setup_threshold": setup.get("threshold"),
                "probability": playbook.get("probability"),
                "expected_value": playbook.get("expected_value"),
            }
        )
        model = {
            "package_id": self.package.package_id,
            "package_path": str(self.package.path),
            "package_sha256": self.package.package_sha256,
            "schema_version": TRAINED_PACKAGE_SCHEMA_VERSION,
            "promotion_scope": self.package.promotion_scope,
            "evidence_status": self.package.evidence_status,
            "production_ready": self.package.production_ready,
            "probability": round(probability, 8),
            "expected_value": round(ev, 8) if ev is not None else None,
            "min_probability": self.package.min_probability,
            "feature_schema_version": self.package.feature_schema_version,
        }
        return {
            "admission": admission,
            "reasons": reasons,
            "family_id": family_id,
            "asset": self.adapter.asset,
            "side": side,
            "setup_value": precheck.get("setup_value"),
            "score": playbook.get("score"),
            "max_score": playbook.get("max_score"),
            "axes": playbook.get("axes") or [],
            "probability": round(probability, 8),
            "model_probability": round(probability, 8),
            "playbook_probability": playbook.get("probability"),
            "expected_value": round(ev, 8) if ev is not None else None,
            "band_id": band.get("id"),
            "band_cap": band.get("cap"),
            "payout_rate": payout_value,
            "playbook": playbook,
            "model": model,
            "decision_head": self.head_id,
            "require_production_evidence": require,
        }


__all__ = ["TrainedHead"]
