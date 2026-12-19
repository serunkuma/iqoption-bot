"""Handoff contracts between the frozen v3 playbook/scorecard and later V6 phases.

Phase 2 (this bundle) is the single shared source of truth for future manual
and trained modes.  It intentionally does not implement manual calibration
profiles, trained v6 packages, admission cutover, promotion governance, or the
risk-layer integration.  This module exposes the stable scoring entry point and
the required identity fields those phases must satisfy when they consume the
same frozen bundle.

Nothing here activates a live/manual/trained path; the current runtime stays
unchanged until a later phase explicitly wires these contracts.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from .playbook_v3 import (
    BUNDLE_ID,
    DEFAULT_EV_BANDS,
    PLAYBOOK_V3_SCHEMA_VERSION,
    SIGNAL_GENERATION,
    evaluate_playbook,
    load_bundle,
    verify_bundle,
)
from .v6_features import V6_FEATURE_SCHEMA_VERSION, extract_v6_features
from .v6_labels import LABEL_CONTRACT_VERSION

HANDOFF_CONTRACT_VERSION = "6.0.0"
V6_ENGINE_VERSION = "v6"

MANUAL_V6_PROFILE_REQUIRED_FIELDS = (
    "schema_version",
    "asset",
    "signal_generation",
    "feature_schema_version",
    "playbook_bundle_id",
    "playbook_bundle_sha256",
    "dataset_sha256",
    "calibration",
    "condition_risk",
    "allowed_families",
    "signal_cooldown_seconds",
    "fit_metadata",
)

TRAINED_V6_PACKAGE_REQUIRED_FIELDS = (
    "schema_version",
    "asset",
    "signal_generation",
    "feature_schema_version",
    "label_contract_version",
    "playbook_bundle_id",
    "playbook_bundle_sha256",
    "dataset_sha256",
    "model_artifact",
    "threshold",
    "payout_rate",
    "promotion_scope",
)


def bundle_identity(bundle_dir: Path | str) -> Dict[str, Any]:
    """Return the verified identity later phases must pin verbatim."""

    path = Path(bundle_dir)
    verification = verify_bundle(path)
    if not verification.get("ok"):
        issues = "; ".join(verification.get("issues") or [])
        raise ValueError(f"v3 bundle failed verification: {issues}")
    bundle = load_bundle(path)
    manifest = bundle["manifest"]
    return {
        "bundle_dir": str(path),
        "bundle_id": manifest.get("bundle_id"),
        "schema_version": manifest.get("schema_version"),
        "signal_generation": manifest.get("signal_generation"),
        "feature_schema_version": manifest.get("feature_schema_version"),
        "label_contract_version": manifest.get("label_contract_version"),
        "source_dataset": manifest.get("source_dataset"),
        "evidence_status": manifest.get("evidence_status"),
        "production_ready": bool(manifest.get("production_ready")),
        "files": dict(manifest.get("files") or {}),
    }


def score_candidate(
    bundle: Mapping[str, Any],
    candidate_row: Mapping[str, Any],
    payout_rate: float,
    *,
    require_production_evidence: bool = True,
    evidence_status: Optional[str] = None,
) -> Dict[str, Any]:
    """Shared deterministic scoring API for future manual/trained v6 heads.

    ``bundle`` is the mapping returned by ``load_bundle``. Features are built
    only from causal trigger-time fields; outcome/label fields are ignored by
    the extractor. Admission is fail-closed unless production evidence exists
    when ``require_production_evidence`` is true.
    """

    manifest = bundle.get("manifest") or {}
    bands_doc = bundle.get("bands") or {}
    bands = bands_doc.get("bands") if isinstance(bands_doc, Mapping) else None
    features = extract_v6_features(candidate_row)
    evaluation = evaluate_playbook(
        bundle.get("playbook") or {},
        bundle.get("scorecard") or {},
        bands or DEFAULT_EV_BANDS,
        features,
        float(payout_rate),
        require_production_evidence=bool(require_production_evidence),
        evidence_status=evidence_status
        if evidence_status is not None
        else manifest.get("evidence_status"),
    )
    return {
        "handoff_contract_version": HANDOFF_CONTRACT_VERSION,
        "bundle_id": manifest.get("bundle_id"),
        "schema_version": manifest.get("schema_version"),
        "feature_schema_version": manifest.get("feature_schema_version"),
        "label_contract_version": manifest.get("label_contract_version"),
        "evidence_status": manifest.get("evidence_status"),
        "production_ready": bool(manifest.get("production_ready")),
        "features": features,
        "evaluation": evaluation,
    }


def handoff_contract() -> Dict[str, Any]:
    """Describe the not-yet-implemented downstream phases and their pins."""

    return {
        "contract_version": HANDOFF_CONTRACT_VERSION,
        "engine_version": V6_ENGINE_VERSION,
        "signal_generation": SIGNAL_GENERATION,
        "shared_bundle": {
            "bundle_id": BUNDLE_ID,
            "schema_version": PLAYBOOK_V3_SCHEMA_VERSION,
            "feature_schema_version": V6_FEATURE_SCHEMA_VERSION,
            "label_contract_version": LABEL_CONTRACT_VERSION,
            "required_files": [
                "playbook.json",
                "scorecard.json",
                "bands.json",
                "manifest.json",
                "examples/worked_example.json",
            ],
            "activation_rule": (
                "A phase may consume this bundle only after loading and verifying "
                "manifest hashes; admission requires production_ready evidence "
                "unless explicitly running in a research/shadow scope."
            ),
        },
        "manual_v6_profile": {
            "status": "not_implemented",
            "required_fields": list(MANUAL_V6_PROFILE_REQUIRED_FIELDS),
            "shared_input": "v6_features.extract_v6_features(candidate_row)",
            "shared_scorer": "v6_handoff.score_candidate(bundle, candidate_row, payout_rate)",
            "notes": "Calibration/probability/EV/condition-risk must sit on top of this shared bundle, never replace it.",
        },
        "trained_v6_package": {
            "status": "not_implemented",
            "required_fields": list(TRAINED_V6_PACKAGE_REQUIRED_FIELDS),
            "shared_input": "v6_features.extract_v6_features(candidate_row)",
            "notes": "Package schema 9 is reserved for a later phase; current v4/v5 package dispatch stays unchanged.",
        },
        "admission_runtime_cutover": {
            "status": "not_implemented",
            "notes": "Current manual/trained runtime admission paths remain unchanged until a later cutover.",
        },
        "promotion_governance": {
            "status": "not_implemented",
            "notes": "Bundle manifest exposes promotion.status/evidence_status for later governance tooling.",
        },
        "risk_layer": {
            "status": "not_implemented",
            "notes": "Martingale and dynamic sizing stay downstream of validated probability/EV; they are not removed or wired here.",
        },
    }


__all__ = [
    "HANDOFF_CONTRACT_VERSION",
    "MANUAL_V6_PROFILE_REQUIRED_FIELDS",
    "TRAINED_V6_PACKAGE_REQUIRED_FIELDS",
    "V6_ENGINE_VERSION",
    "bundle_identity",
    "handoff_contract",
    "score_candidate",
]
