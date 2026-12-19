"""Native v6 trained package format (schema 9.0.0).

This is intentionally separate from legacy v5 trained packages (schema 8) and
from the v5 playbook/scorecard track. A v6 trained package is bound to one
frozen v4 playbook bundle, one asset, and the fixed v6 trained feature list.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from engines.signal.event_driven.playbook_v4 import PRICE_FEATURE_NAMES

from .contracts import (
    SIGNAL_V6_ENGINE,
    SIGNAL_V6_MODES,
    TRAINED_FEATURE_SCHEMA_VERSION,
    TRAINED_PACKAGE_FORMAT,
    TRAINED_PACKAGE_SCHEMA_VERSION,
)
from .features import PLAYBOOK_FEATURE_NAMES, feature_names_for_families

REQUIRED_STATE_EVIDENCE = ("discovery_only", "insufficient_validation", "validation_failed", "holdout_positive")


def _finite(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _sigmoid(x: float) -> float:
    if x >= 0:
        z = math.exp(-min(x, 60.0))
        return 1.0 / (1.0 + z)
    z = math.exp(max(x, -60.0))
    return z / (1.0 + z)


@dataclass(frozen=True)
class SignalV6TrainedPackage:
    path: Path
    payload: Mapping[str, Any]
    package_sha256: str
    package_id: str
    asset: str
    feature_schema_version: str
    feature_names: Tuple[str, ...]
    family_ids: Tuple[str, ...]
    medians: Mapping[str, float]
    means: Tuple[float, ...]
    scales: Tuple[float, ...]
    coefficients: Tuple[float, ...]
    intercept: float
    min_probability: float
    payout_rate: Optional[float]
    evidence_status: str
    production_ready: bool
    promotion_scope: str
    playbook_bundle_id: str
    playbook_schema_version: str
    playbook_files: Mapping[str, str]

    def feature_vector(self, features: Mapping[str, Any]) -> List[float]:
        values: List[float] = []
        for name in self.feature_names:
            raw = features.get(name)
            number = _finite(raw)
            if number is None:
                number = float(self.medians.get(name, 0.0))
            values.append(number)
        return values

    def predict(self, features: Mapping[str, Any]) -> float:
        values = self.feature_vector(features)
        total = float(self.intercept)
        for value, mean, scale, coef in zip(
            values, self.means, self.scales, self.coefficients
        ):
            total += ((value - mean) / scale) * coef
        return max(1e-6, min(1.0 - 1e-6, _sigmoid(total)))

    def verify_against_bundle(self, bundle: Mapping[str, Any]) -> None:
        manifest = bundle.get("manifest") or {}
        if str(manifest.get("bundle_id") or "") != self.playbook_bundle_id:
            raise ValueError(
                f"v6 trained package {self.package_id!r} expects playbook bundle "
                f"{self.playbook_bundle_id!r}, got {manifest.get('bundle_id')!r}"
            )
        if str(manifest.get("schema_version") or "") != self.playbook_schema_version:
            raise ValueError(
                "v6 trained package playbook schema version mismatch: "
                f"{self.playbook_schema_version!r} != {manifest.get('schema_version')!r}"
            )
        actual_files = {
            str(k): str(v) for k, v in (manifest.get("files") or {}).items()
        }
        if dict(self.playbook_files) != actual_files:
            raise ValueError("v6 trained package playbook bundle hashes mismatch")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "path": str(self.path),
            "package_sha256": self.package_sha256,
            "package_id": self.package_id,
            "asset": self.asset,
            "schema_version": TRAINED_PACKAGE_SCHEMA_VERSION,
            "package_format": TRAINED_PACKAGE_FORMAT,
            "feature_schema_version": self.feature_schema_version,
            "family_ids": list(self.family_ids),
            "min_probability": self.min_probability,
            "payout_rate": self.payout_rate,
            "evidence_status": self.evidence_status,
            "production_ready": self.production_ready,
            "promotion_scope": self.promotion_scope,
            "playbook_bundle_id": self.playbook_bundle_id,
            "playbook_schema_version": self.playbook_schema_version,
        }


def _validate_payload(payload: Mapping[str, Any], *, path: Path) -> Dict[str, Any]:
    errors: List[str] = []
    if payload.get("schema_version") != TRAINED_PACKAGE_SCHEMA_VERSION:
        errors.append(
            f"schema_version={payload.get('schema_version')!r}; expected {TRAINED_PACKAGE_SCHEMA_VERSION!r}"
        )
    if payload.get("package_format") != TRAINED_PACKAGE_FORMAT:
        errors.append(
            f"package_format={payload.get('package_format')!r}; expected {TRAINED_PACKAGE_FORMAT!r}"
        )
    if payload.get("engine") != SIGNAL_V6_ENGINE:
        errors.append(f"engine={payload.get('engine')!r}; expected {SIGNAL_V6_ENGINE!r}")
    if payload.get("mode") not in SIGNAL_V6_MODES or payload.get("mode") != "trained":
        errors.append("package mode must be 'trained'")
    asset = str(payload.get("asset") or "").strip()
    if not asset:
        errors.append("missing asset")
    package_id = str(payload.get("package_id") or "").strip()
    if not package_id:
        errors.append("missing package_id")
    feature_schema = str(payload.get("feature_schema_version") or "").strip()
    if feature_schema != TRAINED_FEATURE_SCHEMA_VERSION:
        errors.append(
            f"feature_schema_version={feature_schema!r}; expected {TRAINED_FEATURE_SCHEMA_VERSION!r}"
        )
    family_ids_raw = payload.get("family_ids")
    if (
        not isinstance(family_ids_raw, (list, tuple))
        or not family_ids_raw
        or any(not isinstance(v, str) or not v for v in family_ids_raw)
        or len(set(family_ids_raw)) != len(family_ids_raw)
    ):
        errors.append("family_ids must be a non-empty unique string list")
        family_ids: List[str] = []
    else:
        family_ids = [str(v) for v in family_ids_raw]
    feature_names_raw = payload.get("feature_names")
    expected_names = feature_names_for_families(family_ids)
    if not isinstance(feature_names_raw, (list, tuple)) or list(feature_names_raw) != expected_names:
        errors.append("feature_names must exactly match the v6 trained feature contract")
    medians_raw = payload.get("medians")
    medians: Dict[str, float] = {}
    if not isinstance(medians_raw, Mapping):
        errors.append("missing medians mapping")
    else:
        for name in expected_names:
            value = _finite(medians_raw.get(name))
            if value is None:
                errors.append(f"missing/non-finite median for {name!r}")
            else:
                medians[name] = float(value)
    model = payload.get("model")
    if not isinstance(model, Mapping):
        errors.append("missing model object")
        model = {}
    if str(model.get("type") or "") != "logistic_regression":
        errors.append("model.type must be 'logistic_regression'")
    coefficients = [_finite(v) for v in (model.get("coefficients") or [])]
    means = [_finite(v) for v in (model.get("mean") or [])]
    scales = [_finite(v) for v in (model.get("scale") or [])]
    intercept = _finite(model.get("intercept"))
    if any(v is None for v in coefficients) or len(coefficients) != len(expected_names):
        errors.append("model.coefficients length/finite mismatch")
    if any(v is None for v in means) or len(means) != len(expected_names):
        errors.append("model.mean length/finite mismatch")
    if any(v is None for v in scales) or len(scales) != len(expected_names):
        errors.append("model.scale length/finite mismatch")
    if any(v is not None and abs(float(v)) <= 1e-12 for v in scales):
        errors.append("model.scale values must be non-zero")
    if intercept is None:
        errors.append("model.intercept must be finite")
    admission = payload.get("admission")
    if not isinstance(admission, Mapping):
        errors.append("missing admission object")
        admission = {}
    min_probability = _finite(admission.get("min_probability", 0.0))
    if min_probability is None or not (0.0 <= min_probability <= 1.0):
        errors.append("admission.min_probability must be in [0, 1]")
    payout_rate = _finite(admission.get("payout_rate"))
    if payout_rate is not None and not (0.0 < payout_rate < 1.0):
        errors.append("admission.payout_rate must be in (0, 1)")
    bundle = payload.get("playbook_bundle")
    if not isinstance(bundle, Mapping):
        errors.append("missing playbook_bundle binding")
        bundle = {}
    bundle_id = str(bundle.get("bundle_id") or "").strip()
    bundle_schema = str(bundle.get("schema_version") or "").strip()
    bundle_files = bundle.get("files")
    if not bundle_id:
        errors.append("missing playbook_bundle.bundle_id")
    if not bundle_schema:
        errors.append("missing playbook_bundle.schema_version")
    if not isinstance(bundle_files, Mapping) or not bundle_files:
        errors.append("playbook_bundle.files must be a non-empty mapping")
        bundle_files = {}
    evidence_status = str(payload.get("evidence_status") or "")
    if evidence_status not in REQUIRED_STATE_EVIDENCE:
        errors.append(f"invalid evidence_status {evidence_status!r}")
    production_ready = bool(payload.get("production_ready"))
    if production_ready and evidence_status != "holdout_positive":
        errors.append("production_ready requires evidence_status='holdout_positive'")
    promotion_scope = str(payload.get("promotion_scope") or "paper").strip().lower()
    if promotion_scope not in ("paper", "demo", "live"):
        errors.append(f"invalid promotion_scope {promotion_scope!r}")
    if promotion_scope == "live" and not production_ready:
        errors.append("promotion_scope='live' requires production_ready=true")
    if errors:
        raise ValueError(
            f"invalid v6 trained package {path}: " + "; ".join(errors)
        )
    return {
        "asset": asset,
        "package_id": package_id,
        "feature_schema_version": feature_schema,
        "family_ids": tuple(family_ids),
        "feature_names": tuple(str(v) for v in expected_names),
        "medians": medians,
        "model": {
            "coefficients": tuple(float(v) for v in coefficients),
            "mean": tuple(float(v) for v in means),
            "scale": tuple(float(v) for v in scales),
            "intercept": float(intercept),
        },
        "min_probability": float(min_probability),
        "payout_rate": float(payout_rate) if payout_rate is not None else None,
        "playbook_bundle_id": bundle_id,
        "playbook_schema_version": bundle_schema,
        "playbook_files": {str(k): str(v) for k, v in bundle_files.items()},
        "evidence_status": evidence_status,
        "production_ready": production_ready,
        "promotion_scope": promotion_scope,
    }


def load_v6_trained_package(
    path: Path | str,
    *,
    expected_asset: Optional[str] = None,
    bundle: Optional[Mapping[str, Any]] = None,
) -> SignalV6TrainedPackage:
    package_path = Path(path)
    if not package_path.is_file():
        raise FileNotFoundError(f"v6 trained package manifest not found: {package_path}")
    raw_bytes = package_path.read_bytes()
    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid JSON in v6 trained package {package_path}: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise ValueError(f"v6 trained package must be a JSON object: {package_path}")
    parsed = _validate_payload(payload, path=package_path)
    if expected_asset is not None and parsed["asset"] != expected_asset:
        raise ValueError(
            f"v6 trained package asset {parsed['asset']!r} does not match {expected_asset!r}"
        )
    package = SignalV6TrainedPackage(
        path=package_path,
        payload=dict(payload),
        package_sha256=hashlib.sha256(raw_bytes).hexdigest(),
        package_id=parsed["package_id"],
        asset=parsed["asset"],
        feature_schema_version=parsed["feature_schema_version"],
        feature_names=parsed["feature_names"],
        family_ids=parsed["family_ids"],
        medians=parsed["medians"],
        means=parsed["model"]["mean"],
        scales=parsed["model"]["scale"],
        coefficients=parsed["model"]["coefficients"],
        intercept=parsed["model"]["intercept"],
        min_probability=parsed["min_probability"],
        payout_rate=parsed["payout_rate"],
        evidence_status=parsed["evidence_status"],
        production_ready=parsed["production_ready"],
        promotion_scope=parsed["promotion_scope"],
        playbook_bundle_id=parsed["playbook_bundle_id"],
        playbook_schema_version=parsed["playbook_schema_version"],
        playbook_files=parsed["playbook_files"],
    )
    if bundle is not None:
        package.verify_against_bundle(bundle)
    return package


def verify_v6_trained_package(
    path: Path | str,
    *,
    expected_asset: Optional[str] = None,
    bundle_dir: Optional[Path | str] = None,
) -> Dict[str, Any]:
    try:
        bundle = None
        if bundle_dir is not None:
            from engines.signal.event_driven.playbook_v4 import load_bundle, verify_bundle

            verification = verify_bundle(bundle_dir)
            if not verification.get("ok"):
                raise ValueError(
                    "playbook bundle failed verification: "
                    + "; ".join(verification.get("issues") or [])
                )
            bundle = load_bundle(bundle_dir)
        package = load_v6_trained_package(
            path, expected_asset=expected_asset, bundle=bundle
        )
    except (OSError, ValueError) as exc:
        return {"ok": False, "issues": [str(exc)]}
    return {
        "ok": True,
        "issues": [],
        "package": package.to_dict(),
        "feature_count": len(package.feature_names),
        "family_ids": list(package.family_ids),
    }


__all__ = [
    "SignalV6TrainedPackage",
    "load_v6_trained_package",
    "verify_v6_trained_package",
]
