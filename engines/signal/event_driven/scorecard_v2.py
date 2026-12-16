"""Deterministic v2 scorecard: explicit point rules, lookup table, and 8 bands.

This module is pure and causal. A candidate's manual probability can be
reproduced by hand:

1. evaluate every axis point component against the flat context-card row;
2. sum points and apply the playbook's integer score offset;
3. look up the shared ``probabilities_by_total`` table;
4. classify the 8-band ladder.

No fitted per-axis latent model or constant playbook probability estimate is
consulted here.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Mapping, Sequence, Tuple

from .playbook import match_predicate

SCORECARD_V2_SCHEMA_VERSION = "2.0.0"
BANDS_V2_SCHEMA_VERSION = "2.0.0"

#: Canonical eight-band vocabulary. Thresholds are per profile/risk policy.
CANONICAL_BAND_SPECS: Tuple[Tuple[str, str, float], ...] = (
    ("below_breakeven", "deny", 1.0),
    ("edge_low_1", "allow_fixed", 1.0),
    ("edge_low_2", "allow_fixed", 1.0),
    ("edge_low_3", "allow_fixed", 1.0),
    ("edge_moderate_1", "allow", 1.25),
    ("edge_moderate_2", "allow", 1.5),
    ("edge_high_1", "allow", 1.75),
    ("edge_high_2", "allow", 2.0),
)
CANONICAL_BAND_IDS: Tuple[str, ...] = tuple(item[0] for item in CANONICAL_BAND_SPECS)
BAND_ID_SET = frozenset(CANONICAL_BAND_IDS)


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def score_axes_v2(
    row: Mapping[str, Any],
    scorecard: Mapping[str, Any],
) -> Dict[str, Any]:
    """Evaluate deterministic integer point components for every axis."""
    axes_out: Dict[str, Any] = {}
    total = 0
    total_max = 0
    for axis in scorecard.get("axes") or ():
        axis_id = str(axis.get("id") or "")
        max_score = int(axis.get("max_score", 0) or 0)
        raw_points = 0
        matched: List[str] = []
        component_results: List[Dict[str, Any]] = []
        for component in axis.get("components") or ():
            if not isinstance(component, Mapping):
                continue
            points = int(component.get("points", 1) or 0)
            matched_component = points > 0 and match_predicate(
                row, component.get("when")
            )
            component_results.append(
                {
                    "id": str(component.get("id") or "component"),
                    "points": points,
                    "matched": bool(matched_component),
                }
            )
            if matched_component:
                raw_points += points
                matched.append(str(component.get("id") or "component"))
        score = max(0, min(max_score, int(raw_points)))
        axes_out[axis_id] = {
            "score": score,
            "max_score": max_score,
            "raw": (score / max_score) if max_score > 0 else 0.0,
            "raw_points": int(raw_points),
            "capped": raw_points > max_score,
            "matched_components": matched,
            "components": component_results,
        }
        total += score
        total_max += max_score
    return {"axes": axes_out, "total_score": total, "total_max": total_max}


def effective_score_v2(
    total_score: int,
    total_max: int,
    playbook: Mapping[str, Any],
) -> int:
    """Apply the playbook's explicit integer score offset and clamp."""
    offset = int(playbook.get("score_offset", 0) or 0)
    return max(0, min(int(total_max), int(total_score) + offset))


def calibration_probability_v2(
    effective_score: int,
    scorecard: Mapping[str, Any],
) -> float:
    calibration = scorecard.get("calibration") or {}
    table = calibration.get("probabilities_by_total") or {}
    score = int(effective_score)
    if str(score) in table:
        value = _num(table[str(score)])
        if value is not None:
            return max(0.0, min(1.0, float(value)))
    # Sparse table fallback: nearest defined score (tables should be complete).
    available = []
    for key, raw in table.items():
        try:
            key_int = int(key)
        except (TypeError, ValueError):
            continue
        number = _num(raw)
        if number is None:
            continue
        available.append((key_int, max(0.0, min(1.0, float(number)))))
    if not available:
        return 0.5
    key_int, value = min(available, key=lambda item: (abs(item[0] - score), item[0]))
    return value


def score_candidate_v2(
    row: Mapping[str, Any],
    playbook: Mapping[str, Any],
    scorecard: Mapping[str, Any],
) -> Dict[str, Any]:
    """Full reproducible score -> offset -> table probability calculation."""
    axis_result = score_axes_v2(row, scorecard)
    total = int(axis_result["total_score"])
    total_max = int(axis_result["total_max"])
    offset = int(playbook.get("score_offset", 0) or 0)
    effective = effective_score_v2(total, total_max, playbook)
    probability = calibration_probability_v2(effective, scorecard)
    calibration = scorecard.get("calibration") or {}
    payout = _num(calibration.get("payout_rate"))
    breakeven = _num(calibration.get("breakeven"))
    if breakeven is None and payout is not None and payout > -1.0:
        breakeven = 1.0 / (1.0 + payout)
    edge = None if breakeven is None else round(float(probability) - breakeven, 6)
    expected_value = (
        None
        if payout is None
        else round(float(probability) * (1.0 + payout) - 1.0, 6)
    )
    return {
        "scorecard_id": scorecard.get("scorecard_id"),
        "scorecard_version": scorecard.get("scorecard_version"),
        "schema_version": scorecard.get("schema_version"),
        "axes": axis_result["axes"],
        "total_score": total,
        "total_max": total_max,
        "score_offset": offset,
        "effective_score": effective,
        "probability": round(float(probability), 6),
        "probability_source": "scorecard_v2_table",
        "calibration_id": calibration.get("calibration_id"),
        "calibration_sha256": calibration.get("calibration_sha256"),
        "breakeven": None if breakeven is None else round(float(breakeven), 6),
        "payout_rate": payout,
        "edge": edge,
        "expected_value": expected_value,
        "calibration_type": calibration.get("type"),
    }


def validate_v2_band_table(
    bands: Sequence[Mapping[str, Any]],
    *,
    require_complete: bool = True,
) -> List[Dict[str, Any]]:
    """Validate the canonical eight-band vocabulary and normalize entries."""
    if not isinstance(bands, (list, tuple)) or not bands:
        raise ValueError("probability_bands must be a non-empty list")
    canonical_meta = {
        band_id: {"admission": admission, "cap": float(cap)}
        for band_id, admission, cap in CANONICAL_BAND_SPECS
    }
    normalized: List[Dict[str, Any]] = []
    seen: set[str] = set()
    last_min: float | None = None
    for raw in bands:
        if not isinstance(raw, Mapping):
            raise ValueError("probability band must be an object")
        band_id = str(raw.get("id") or "").strip()
        if band_id not in BAND_ID_SET:
            raise ValueError(f"unknown probability band id: {band_id!r}")
        if band_id in seen:
            raise ValueError(f"duplicate probability band id: {band_id!r}")
        seen.add(band_id)
        minimum = _num(raw.get("min_probability"))
        cap = _num(raw.get("cap", 1.0))
        if minimum is None or not 0.0 <= minimum <= 1.0:
            raise ValueError(f"probability band {band_id!r} min_probability must be 0..1")
        if cap is None or cap < 1.0:
            raise ValueError(f"probability band {band_id!r} cap must be >= 1.0")
        admission = str(raw.get("admission") or "").strip().lower()
        if admission not in ("deny", "allow_fixed", "allow"):
            raise ValueError(
                f"probability band {band_id!r} admission must be deny/allow_fixed/allow"
            )
        expected = canonical_meta[band_id]
        if admission != expected["admission"]:
            raise ValueError(
                f"probability band {band_id!r} admission must be "
                f"{expected['admission']!r} in the canonical 8-band schema"
            )
        if last_min is None:
            if abs(float(minimum)) > 1e-12:
                raise ValueError("first probability band must start at 0.0")
        elif float(minimum) <= last_min:
            raise ValueError(
                "probability band thresholds must be strictly increasing"
            )
        last_min = float(minimum)
        entry = dict(raw)
        entry.update(
            {
                "id": band_id,
                "min_probability": float(minimum),
                "cap": float(expected["cap"]),
                "admission": admission,
            }
        )
        normalized.append(entry)
    if require_complete:
        missing = [band_id for band_id in CANONICAL_BAND_IDS if band_id not in seen]
        if missing or len(normalized) != len(CANONICAL_BAND_IDS):
            raise ValueError(f"probability bands must define all 8 canonical ids: {missing}")
        normalized.sort(key=lambda item: float(item["min_probability"]))
        order = [str(item["id"]) for item in normalized]
        if order != list(CANONICAL_BAND_IDS):
            raise ValueError(
                "probability bands must follow canonical order: "
                f"{list(CANONICAL_BAND_IDS)}"
            )
    return normalized


def band_score_cutoffs(
    scorecard: Mapping[str, Any],
    playbook: Mapping[str, Any],
    bands: Sequence[Mapping[str, Any]],
) -> Dict[str, Any]:
    """Derive minimum total/effective scores for each canonical band floor."""
    total_max = int(scorecard.get("total_max_score") or 0)
    offset = int(playbook.get("score_offset", 0) or 0)
    effective_cutoffs: Dict[str, int | None] = {}
    total_cutoffs: Dict[str, int | None] = {}
    for band in sorted(
        bands, key=lambda item: float(item.get("min_probability", 0.0))
    ):
        minimum = float(band.get("min_probability", 0.0))
        effective_at_total: int | None = None
        total_hit: int | None = None
        for total in range(0, total_max + 1):
            effective = effective_score_v2(total, total_max, playbook)
            probability = calibration_probability_v2(effective, scorecard)
            if probability >= minimum:
                if total_hit is None:
                    total_hit = total
                if effective_at_total is None or effective < effective_at_total:
                    effective_at_total = effective
        total_cutoffs[str(band.get("id"))] = total_hit
        effective_cutoffs[str(band.get("id"))] = (
            effective_score_v2(total_hit, total_max, playbook)
            if total_hit is not None
            else None
        )
    return {
        "effective_score_cutoffs": effective_cutoffs,
        "score_offset": offset,
        "total_score_cutoffs": total_cutoffs,
        "by_band": {
            band_id: {
                "min_probability": float(
                    next(
                        (
                            band.get("min_probability", 0.0)
                            for band in bands
                            if str(band.get("id")) == band_id
                        ),
                        0.0,
                    )
                ),
                "min_total_score": total_cutoffs.get(band_id),
                "min_effective_score": effective_cutoffs.get(band_id),
            }
            for band_id in CANONICAL_BAND_IDS
        },
    }


__all__ = [
    "BANDS_V2_SCHEMA_VERSION",
    "BAND_ID_SET",
    "CANONICAL_BAND_IDS",
    "CANONICAL_BAND_SPECS",
    "SCORECARD_V2_SCHEMA_VERSION",
    "band_score_cutoffs",
    "calibration_probability_v2",
    "effective_score_v2",
    "score_axes_v2",
    "score_candidate_v2",
    "validate_v2_band_table",
]
