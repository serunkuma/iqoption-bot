"""Causal feature contract for native v6 trained packages on v4 candidates."""

from __future__ import annotations

import math
from typing import Any, Dict, List, Mapping, Optional, Sequence

from engines.signal.event_driven.playbook_v4 import PRICE_FEATURE_NAMES

from .contracts import TRAINED_FEATURE_SCHEMA_VERSION

PLAYBOOK_FEATURE_NAMES: tuple[str, ...] = (
    "playbook_score",
    "playbook_max_score",
    "playbook_probability",
    "playbook_expected_value",
)


def feature_names_for_families(family_ids: Sequence[str]) -> List[str]:
    names = list(PRICE_FEATURE_NAMES) + list(PLAYBOOK_FEATURE_NAMES)
    for family_id in family_ids:
        names.append(f"family::{family_id}")
    return names


def _finite_or_none(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def feature_dict_for_candidate(
    price_features: Mapping[str, Any],
    playbook_evaluation: Mapping[str, Any],
    family_id: str,
    family_ids: Sequence[str],
) -> Dict[str, Optional[float]]:
    """Build the fixed-order named feature mapping for one candidate.

    Values are causal: price features at the signal bar and the deterministic
    playbook evaluation for that same bar. Missing values stay ``None`` and are
    filled from package medians by the runtime/trainer.
    """

    out: Dict[str, Optional[float]] = {}
    for name in PRICE_FEATURE_NAMES:
        out[name] = _finite_or_none(price_features.get(name))
    out["playbook_score"] = _finite_or_none(playbook_evaluation.get("score"))
    out["playbook_max_score"] = _finite_or_none(playbook_evaluation.get("max_score"))
    out["playbook_probability"] = _finite_or_none(
        playbook_evaluation.get("probability")
    )
    out["playbook_expected_value"] = _finite_or_none(
        playbook_evaluation.get("expected_value")
    )
    for fid in family_ids:
        out[f"family::{fid}"] = 1.0 if str(fid) == str(family_id) else 0.0
    return out


__all__ = [
    "PLAYBOOK_FEATURE_NAMES",
    "TRAINED_FEATURE_SCHEMA_VERSION",
    "feature_dict_for_candidate",
    "feature_names_for_families",
]
