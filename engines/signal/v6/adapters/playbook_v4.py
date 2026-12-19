"""V4 price-only playbook adapter for the shared Signal Engine v6."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from engines.signal.event_driven.playbook_v4 import (
    PRICE_FEATURE_SCHEMA_VERSION,
    evaluate_v4_candidate,
    expected_value,
    load_bundle,
    score_v4_features,
    verify_bundle,
)

from ..contracts import PlaybookBundleIdentity


def _finite(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _clean_names(value: Any) -> Tuple[str, ...]:
    if value is None:
        return ()
    raw = [value] if isinstance(value, str) else list(value)
    cleaned: List[str] = []
    for item in raw:
        text = str(item or "").strip()
        if not text:
            raise ValueError("family allow/deny entries must be non-empty")
        if text in cleaned:
            raise ValueError(f"duplicate family entry: {text!r}")
        cleaned.append(text)
    return tuple(cleaned)


def setup_matches(
    setup: Mapping[str, Any], features: Mapping[str, Any]
) -> Optional[float]:
    feature = str(setup.get("feature") or "")
    value = _finite(features.get(feature))
    threshold = _finite(setup.get("threshold"))
    if value is None or threshold is None:
        return None
    operator = str(setup.get("operator") or ">=")
    if operator == ">=":
        ok = value >= threshold
    elif operator == ">":
        ok = value > threshold
    elif operator == "<=":
        ok = value <= threshold
    elif operator == "<":
        ok = value < threshold
    else:
        ok = False
    return value if ok else None


def _is_watch(family: Mapping[str, Any]) -> bool:
    status = str(family.get("status") or "excluded")
    return status in ("watch", "production")


class PlaybookV4Adapter:
    """Load/verify a v4 bundle and evaluate candidates for one asset."""

    adapter_id = "playbook_v4"

    def __init__(
        self,
        bundle_dir: Path | str,
        asset: str,
        *,
        allow_watch_families: bool = False,
        enabled_families: Sequence[str] = (),
        disabled_families: Sequence[str] = (),
        require_production_evidence: bool = False,
    ) -> None:
        self.bundle_dir = Path(bundle_dir)
        verification = verify_bundle(self.bundle_dir)
        if not verification.get("ok"):
            raise ValueError(
                "v4 playbook bundle failed verification: "
                + "; ".join(verification.get("issues") or [])
            )
        self.bundle = load_bundle(self.bundle_dir)
        self.asset = str(asset)
        manifest = self.bundle.get("manifest") or {}
        self.bundle_id = str(manifest.get("bundle_id") or "")
        self.bundle_schema_version = str(manifest.get("schema_version") or "")
        self.evidence_status = str(manifest.get("evidence_status") or "")
        self.production_ready = bool(manifest.get("production_ready"))
        self.require_production_evidence = bool(require_production_evidence)
        self.allow_watch_families = bool(allow_watch_families)
        self.enabled_families = _clean_names(enabled_families)
        self.disabled_families = _clean_names(disabled_families)
        overlap = set(self.enabled_families) & set(self.disabled_families)
        if overlap:
            raise ValueError(
                f"signal_v6 enabled_families and disabled_families overlap: {sorted(overlap)}"
            )
        self.all_families = [
            dict(item)
            for item in (self.bundle.get("playbook") or {}).get("families") or []
            if isinstance(item, Mapping) and str(item.get("asset") or "") == self.asset
        ]
        known_ids = {str(item.get("family_id")) for item in self.all_families}
        for requested in (*self.enabled_families, *self.disabled_families):
            if requested not in known_ids:
                raise ValueError(
                    f"signal_v6 family {requested!r} is not defined for asset "
                    f"{self.asset!r}; known families: {sorted(known_ids)}"
                )
        selected: List[Dict[str, Any]] = []
        for family in self.all_families:
            family_id = str(family.get("family_id") or "")
            if self.enabled_families and family_id not in self.enabled_families:
                continue
            if family_id in self.disabled_families:
                continue
            status = str(family.get("status") or "excluded")
            if status not in ("production", "watch"):
                continue
            if status == "watch" and not self.allow_watch_families:
                continue
            selected.append(family)
        if not selected:
            raise ValueError(
                f"signal_v6 bundle has no enabled family for asset {self.asset!r} "
                f"(enabled={self.enabled_families}, disabled={self.disabled_families}, "
                f"allow_watch_families={self.allow_watch_families}, "
                f"evidence_status={self.evidence_status!r})"
            )
        self.families = selected
        self._by_id = {
            str(family.get("family_id")): family for family in self.families
        }
        self.scorecard = self.bundle.get("scorecard") or {}
        bands_doc = self.bundle.get("bands") or {}
        self.bands = bands_doc.get("bands") if isinstance(bands_doc, Mapping) else bands_doc
        self.feature_schema_version = PRICE_FEATURE_SCHEMA_VERSION

    @property
    def family_ids(self) -> Tuple[str, ...]:
        return tuple(str(f.get("family_id") or "") for f in self.families)

    @property
    def all_family_ids(self) -> Tuple[str, ...]:
        return tuple(str(f.get("family_id") or "") for f in self.all_families)

    @property
    def manifest_files(self) -> Mapping[str, str]:
        return dict((self.bundle.get("manifest") or {}).get("files") or {})

    def identity(self) -> PlaybookBundleIdentity:
        return PlaybookBundleIdentity(
            bundle_dir=str(self.bundle_dir),
            bundle_id=self.bundle_id,
            schema_version=self.bundle_schema_version,
            evidence_status=self.evidence_status,
            production_ready=self.production_ready,
            files=self.manifest_files,
        )

    def family(self, family_id: str) -> Optional[Dict[str, Any]]:
        return self._by_id.get(str(family_id))

    def setup_value(
        self, family: Mapping[str, Any], features: Mapping[str, Any]
    ) -> Optional[float]:
        return setup_matches(family.get("setup") or {}, features)

    def evaluate_manual(
        self,
        family_id: str,
        features: Mapping[str, Any],
        payout_rate: Optional[float],
        *,
        state: Mapping[str, Any],
        require_production_evidence: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Exact v4 evaluation for manual mode."""

        require = (
            self.require_production_evidence
            if require_production_evidence is None
            else bool(require_production_evidence)
        )
        return evaluate_v4_candidate(
            self.bundle,
            family_id,
            features,
            payout_rate,
            state=state,
            require_production_evidence=require,
        )

    def precheck_trained(
        self,
        family_id: str,
        features: Mapping[str, Any],
        payout_rate: Optional[float],
        *,
        state: Mapping[str, Any],
    ) -> Dict[str, Any]:
        """Validate causal playbook/setup/state gates without EV admission."""

        family = self.family(family_id)
        reasons: List[str] = []
        if family is None:
            reasons.append("family_missing")
            return {
                "family": None,
                "reasons": reasons,
                "setup_value": None,
                "playbook": {},
            }
        status = str(family.get("status") or "excluded")
        if not _is_watch(family):
            reasons.append("family_excluded")
        setup = family.get("setup") or {}
        setup_value = setup_matches(setup, features)
        if setup_value is None:
            reasons.append("setup_not_met")
        signal_ts = _finite(state.get("signal_timestamp"))
        if signal_ts is None:
            reasons.append("missing_timestamp")
        else:
            last_extreme = _finite(state.get("last_extreme_timestamp"))
            quiet_seconds = _finite(setup.get("quiet_seconds")) or 0.0
            if last_extreme is not None and signal_ts - last_extreme < quiet_seconds:
                reasons.append("not_fresh_extreme")
            last_entry = _finite(state.get("last_entry_timestamp"))
            cooldown_seconds = _finite(setup.get("cooldown_seconds")) or 0.0
            if last_entry is not None and signal_ts - last_entry < cooldown_seconds:
                reasons.append("cooldown_active")
        if state.get("entry_allowed") is not True:
            reasons.append("schedule_closed_or_preclose")
        scoring = score_v4_features(self.scorecard, features, family_id=family_id)
        probability = _finite(scoring.get("probability"))
        if probability is None:
            reasons.append("calibration_missing")
        payout = _finite(payout_rate)
        if payout is None or payout <= 0.0:
            reasons.append("payout_missing")
        ev = (
            expected_value(probability, payout)
            if probability is not None and payout is not None and payout > 0.0
            else None
        )
        return {
            "family": family,
            "reasons": reasons,
            "setup_value": setup_value,
            "playbook": {
                "score": scoring.get("score"),
                "max_score": scoring.get("max_score"),
                "axes": scoring.get("axes") or [],
                "probability": probability,
                "expected_value": ev,
                "setup_feature": setup.get("feature"),
                "family_status": family.get("status"),
            },
            "side": str(family.get("side") or "PUT").upper(),
        }


__all__ = ["PlaybookV4Adapter", "setup_matches"]
