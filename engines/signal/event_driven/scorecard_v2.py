"""Deterministic v2 scorecard: explicit point rules, profile calibration, 8 bands.

The shared scorecard/playbook is neutral and contains no asset-fitted
probability table or score offsets.  A manual profile carries its own
asset-specific calibration block::

    calibration.probabilities_by_total  score -> win probability
    calibration.family_offsets         playbook family -> integer offset (-3..3)

A candidate's manual probability is reproducible by hand:

1. evaluate every axis point component against the flat context-card row;
2. sum points and add the profile's family integer offset;
3. look up the profile calibration's ``probabilities_by_total`` table;
4. classify the profile's canonical 8-band ladder (thresholds >= break-even).
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .playbook import BREAKEVEN, match_predicate

SCORECARD_V2_SCHEMA_VERSION = "2.0.0"
BANDS_V2_SCHEMA_VERSION = "2.0.0"
PROFILE_CALIBRATION_METHOD = "score_beta_binomial_pava_plus_family_offsets"
PROFILE_CALIBRATION_SOURCE = "profile_calibration_table"

#: Canonical eight-band vocabulary. Thresholds are per profile/risk policy.
CANONICAL_BAND_SPECS: tuple[tuple[str, str, float], ...] = (
    ("below_breakeven", "deny", 1.0),
    ("edge_low_1", "allow_fixed", 1.0),
    ("edge_low_2", "allow_fixed", 1.0),
    ("edge_low_3", "allow_fixed", 1.0),
    ("edge_moderate_1", "allow", 1.25),
    ("edge_moderate_2", "allow", 1.5),
    ("edge_high_1", "allow", 1.75),
    ("edge_high_2", "allow", 2.0),
)
CANONICAL_BAND_IDS: tuple[str, ...] = tuple(item[0] for item in CANONICAL_BAND_SPECS)
BAND_ID_SET = frozenset(CANONICAL_BAND_IDS)

PROFILE_CALIBRATION_KEYS = frozenset(
    {
        "method",
        "fitted_on_split",
        "fitted_on_asset",
        "prior_strength",
        "prior_mean",
        "probabilities_by_total",
        "family_offsets",
        "support",
        "day_blocked_oof",
        "derivation",
        "calibration_id",
        "calibration_sha256",
        "payout_rate",
        "breakeven",
        "source",
        "notes",
    }
)


def _num(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def validate_profile_calibration(
    calibration: Mapping[str, Any],
    *,
    total_max: int = 15,
    breakeven: float = BREAKEVEN,
) -> Dict[str, Any]:
    """Validate and normalize a profile-local asset calibration block.

    The shared v2 scorecard is neutral; asset-specific probabilities and
    family offsets belong here.
    """
    if not isinstance(calibration, Mapping):
        raise ValueError("profile calibration must be an object")
    unknown = set(calibration) - PROFILE_CALIBRATION_KEYS
    if unknown:
        raise ValueError(f"unknown profile calibration keys: {sorted(unknown)}")
    method = str(calibration.get("method") or PROFILE_CALIBRATION_METHOD)
    if method != PROFILE_CALIBRATION_METHOD:
        raise ValueError(
            f"profile calibration method must be {PROFILE_CALIBRATION_METHOD!r}"
        )
    table_raw = calibration.get("probabilities_by_total")
    if not isinstance(table_raw, Mapping):
        raise ValueError("profile calibration requires probabilities_by_total")
    table: Dict[str, float] = {}
    values: List[float] = []
    for score in range(total_max + 1):
        key = str(score)
        if key not in table_raw:
            raise ValueError(
                f"profile calibration probabilities_by_total missing score {score}"
            )
        value = _num(table_raw[key])
        if value is None or not 0.0 <= value <= 1.0:
            raise ValueError(
                f"profile calibration probability for score {score} must be 0..1"
            )
        if values and float(value) + 1e-9 < values[-1]:
            raise ValueError(
                "profile calibration probabilities_by_total must be non-decreasing"
            )
        table[key] = round(float(value), 6)
        values.append(float(value))

    offsets_raw = calibration.get("family_offsets") or {}
    if not isinstance(offsets_raw, Mapping):
        raise ValueError("profile calibration family_offsets must be an object")
    family_offsets: Dict[str, int] = {}
    for raw_id, raw_offset in offsets_raw.items():
        family_id = str(raw_id).strip()
        if not family_id:
            raise ValueError("profile calibration family offset requires a playbook id")
        if isinstance(raw_offset, bool) or not isinstance(raw_offset, (int, float)):
            raise ValueError(
                f"profile calibration family offset for {family_id!r} must be an integer"
            )
        offset = int(raw_offset)
        if float(raw_offset) != float(offset) or not -3 <= offset <= 3:
            raise ValueError(
                f"profile calibration family offset for {family_id!r} must be -3..3"
            )
        family_offsets[family_id] = offset

    prior_strength = _num(calibration.get("prior_strength"))
    if prior_strength is not None and (prior_strength < 0 or not math.isfinite(prior_strength)):
        raise ValueError("profile calibration prior_strength must be non-negative")
    prior_mean = _num(calibration.get("prior_mean"))
    if prior_mean is not None and not 0.0 <= prior_mean <= 1.0:
        raise ValueError("profile calibration prior_mean must be 0..1")
    normalized: Dict[str, Any] = {
        "method": method,
        "fitted_on_split": str(calibration.get("fitted_on_split") or "discovery"),
        "fitted_on_asset": (
            str(calibration.get("fitted_on_asset"))
            if calibration.get("fitted_on_asset") is not None
            else None
        ),
        "prior_strength": float(prior_strength)
        if prior_strength is not None
        else None,
        "prior_mean": float(prior_mean) if prior_mean is not None else None,
        "probabilities_by_total": table,
        "family_offsets": dict(sorted(family_offsets.items())),
        "support": dict(calibration.get("support") or {}),
        "day_blocked_oof": dict(calibration.get("day_blocked_oof") or {}),
        "derivation": dict(calibration.get("derivation") or {}),
        "payout_rate": (
            float(calibration["payout_rate"])
            if _num(calibration.get("payout_rate")) is not None
            else None
        ),
        "breakeven": (
            float(calibration["breakeven"])
            if _num(calibration.get("breakeven")) is not None
            else round(float(breakeven), 6)
        ),
    }
    for key in ("calibration_id", "calibration_sha256", "source", "notes"):
        if calibration.get(key) is not None:
            normalized[key] = calibration[key]
    return normalized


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


def family_offset_v2(
    playbook: Mapping[str, Any],
    profile_calibration: Optional[Mapping[str, Any]] = None,
) -> int:
    """Return the profile-local family integer offset (default zero)."""
    playbook_id = str(playbook.get("id") or "")
    if isinstance(profile_calibration, Mapping):
        offsets = profile_calibration.get("family_offsets") or {}
        if isinstance(offsets, Mapping) and playbook_id in offsets:
            return int(offsets[playbook_id] or 0)
    # Neutral v2 playbooks carry no shared offset; tolerate explicit zero only.
    shared = playbook.get("score_offset", 0) or 0
    try:
        return int(shared)
    except (TypeError, ValueError):
        return 0


def effective_score_v2(
    total_score: int,
    total_max: int,
    playbook: Mapping[str, Any],
    profile_calibration: Optional[Mapping[str, Any]] = None,
) -> int:
    """Apply the profile-local family integer offset and clamp."""
    offset = family_offset_v2(playbook, profile_calibration)
    return max(0, min(int(total_max), int(total_score) + offset))


def _lookup_table(
    effective_score: int,
    table: Mapping[str, Any],
) -> Optional[float]:
    score = int(effective_score)
    if str(score) in table:
        value = _num(table[str(score)])
        if value is not None:
            return max(0.0, min(1.0, float(value)))
    available: List[tuple[int, float]] = []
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
        return None
    _, value = min(available, key=lambda item: (abs(item[0] - score), item[0]))
    return value


def calibration_probability_v2(
    effective_score: int,
    scorecard: Mapping[str, Any],
    profile_calibration: Optional[Mapping[str, Any]] = None,
) -> Optional[float]:
    """Look up probability from the profile calibration table.

    Legacy shared scorecards with an embedded table are still readable for
    synthetic tests/old artifacts, but the frozen neutral v2 bundle rejects
    them.  Returns ``None`` when no probability source is available.
    """
    if isinstance(profile_calibration, Mapping):
        table = profile_calibration.get("probabilities_by_total") or {}
        if isinstance(table, Mapping) and table:
            return _lookup_table(effective_score, table)
    calibration = scorecard.get("calibration") or {}
    table = calibration.get("probabilities_by_total") if isinstance(calibration, Mapping) else None
    if isinstance(table, Mapping) and table:
        return _lookup_table(effective_score, table)
    return None


def score_candidate_v2(
    row: Mapping[str, Any],
    playbook: Mapping[str, Any],
    scorecard: Mapping[str, Any],
    profile_calibration: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Full reproducible score -> profile offset -> profile table calculation."""
    axis_result = score_axes_v2(row, scorecard)
    total = int(axis_result["total_score"])
    total_max = int(axis_result["total_max"])
    offset = family_offset_v2(playbook, profile_calibration)
    effective = effective_score_v2(total, total_max, playbook, profile_calibration)
    probability = calibration_probability_v2(
        effective, scorecard, profile_calibration
    )
    calibration = scorecard.get("calibration") or {}
    payout = _num(calibration.get("payout_rate"))
    if payout is None:
        payout = _num(scorecard.get("payout_rate"))
    if payout is None and isinstance(profile_calibration, Mapping):
        payout = _num(profile_calibration.get("payout_rate"))
    breakeven = _num(calibration.get("breakeven"))
    if breakeven is None:
        breakeven = _num(scorecard.get("breakeven"))
    if breakeven is None and isinstance(profile_calibration, Mapping):
        breakeven = _num(profile_calibration.get("breakeven"))
    if breakeven is None and payout is not None and payout > -1.0:
        breakeven = 1.0 / (1.0 + payout)
    if probability is None:
        source = "unavailable"
        edge = None
        expected_value = None
    else:
        source = (
            PROFILE_CALIBRATION_SOURCE
            if isinstance(profile_calibration, Mapping)
            and (profile_calibration.get("probabilities_by_total") or {})
            else "scorecard_v2_table"
        )
        edge = None if breakeven is None else round(probability - float(breakeven), 6)
        expected_value = (
            None
            if payout is None
            else round(probability * (1.0 + float(payout)) - 1.0, 6)
        )
    profile_meta = (
        profile_calibration
        if isinstance(profile_calibration, Mapping)
        else {}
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
        "probability": None if probability is None else round(float(probability), 6),
        "probability_source": source,
        "calibration_id": (
            profile_meta.get("calibration_id")
            or calibration.get("calibration_id")
        ),
        "calibration_sha256": (
            profile_meta.get("calibration_sha256")
            or calibration.get("calibration_sha256")
        ),
        "breakeven": None if breakeven is None else round(float(breakeven), 6),
        "payout_rate": payout,
        "edge": edge,
        "expected_value": expected_value,
        "calibration_type": calibration.get("type") or "profile_calibration",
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
    last_min: Optional[float] = None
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


def validate_profile_band_table(
    bands: Sequence[Mapping[str, Any]],
    *,
    breakeven: float = BREAKEVEN,
) -> List[Dict[str, Any]]:
    """Canonical 8 bands with action floors never below break-even."""
    normalized = validate_v2_band_table(bands)
    edge_low = next(
        band for band in normalized if str(band.get("id")) == "edge_low_1"
    )
    if float(edge_low["min_probability"]) + 1e-6 < float(breakeven):
        raise ValueError(
            "profile probability_bands edge_low_1 floor must not be below break-even "
            f"({float(breakeven):.6f}); got {edge_low['min_probability']}"
        )
    return normalized


def band_score_cutoffs(
    scorecard: Mapping[str, Any],
    playbook: Mapping[str, Any],
    bands: Sequence[Mapping[str, Any]],
    profile_calibration: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Derive minimum total/effective scores for each canonical band floor."""
    total_max = int(scorecard.get("total_max_score") or 0)
    offset = family_offset_v2(playbook, profile_calibration)
    effective_cutoffs: Dict[str, Optional[int]] = {}
    total_cutoffs: Dict[str, Optional[int]] = {}
    for band in sorted(
        bands, key=lambda item: float(item.get("min_probability", 0.0))
    ):
        minimum = float(band.get("min_probability", 0.0))
        effective_at_total: Optional[int] = None
        total_hit: Optional[int] = None
        for total in range(0, total_max + 1):
            effective = effective_score_v2(
                total, total_max, playbook, profile_calibration
            )
            probability = calibration_probability_v2(
                effective, scorecard, profile_calibration
            )
            if probability is not None and probability >= minimum:
                if total_hit is None:
                    total_hit = total
                if effective_at_total is None or effective < effective_at_total:
                    effective_at_total = effective
        total_cutoffs[str(band.get("id"))] = total_hit
        effective_cutoffs[str(band.get("id"))] = (
            effective_score_v2(total_hit, total_max, playbook, profile_calibration)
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
    "PROFILE_CALIBRATION_METHOD",
    "PROFILE_CALIBRATION_SOURCE",
    "SCORECARD_V2_SCHEMA_VERSION",
    "band_score_cutoffs",
    "calibration_probability_v2",
    "effective_score_v2",
    "family_offset_v2",
    "score_axes_v2",
    "score_candidate_v2",
    "validate_profile_band_table",
    "validate_profile_calibration",
    "validate_v2_band_table",
]
