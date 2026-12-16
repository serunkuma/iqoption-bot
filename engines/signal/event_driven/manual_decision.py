"""Shared pure manual-v2 decision primitives for runtime and offline search.

Both the live ``PlaybookMatcher``/``TriggerEngine`` path and the offline
``tools/manual/v2_profiles.py`` simulator must resolve the same playbook, score
the same axes, apply the same profile family offset, look up the same profile
probability table, classify the same canonical 8-band admission, and use the
same cooldown key.  Keeping those operations here prevents the two paths from
drifting.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .playbook import evaluate_vetoes, match_playbook_dna, match_predicate
from .scorecard_v2 import (
    effective_score_v2,
    family_offset_v2,
    calibration_probability_v2,
    score_candidate_v2,
)

ADMISSION_VALUES = ("deny", "allow_fixed", "allow")
OPEN_TRADE_SECONDS = 60.0


def sorted_probability_bands(
    bands: Sequence[Mapping[str, Any]]
) -> List[Dict[str, Any]]:
    return sorted(
        (dict(band) for band in bands),
        key=lambda item: float(item.get("min_probability", 0.0)),
    )


def classify_probability_band(
    probability: Any, bands: Sequence[Mapping[str, Any]]
) -> Optional[Dict[str, Any]]:
    """Return the band whose floor the probability clears, or None."""
    if isinstance(probability, bool) or probability is None:
        return None
    try:
        value = float(probability)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value < 0.0 or value > 1.0:
        return None
    selected: Optional[Dict[str, Any]] = None
    for band in sorted_probability_bands(bands):
        if value >= float(band.get("min_probability", 0.0)):
            selected = band
    return selected


def probability_admission(
    probability: Any, bands: Sequence[Mapping[str, Any]]
) -> Tuple[str, str]:
    """Return ``(band_id, admission)``; unknown probabilities deny."""
    band = classify_probability_band(probability, bands)
    if band is None:
        return "unknown", "deny"
    band_id = str(band.get("id") or "unknown")
    admission = str(band.get("admission") or "").strip().lower()
    if admission not in ADMISSION_VALUES:
        admission = "deny" if band_id == "below_breakeven" else "allow"
    return band_id, admission


def resolve_candidate_band(
    probability: Any, bands: Sequence[Mapping[str, Any]]
) -> Tuple[Dict[str, Any], str, float]:
    """Return normalized ``(band, admission, cap)`` with unknown deny fallback."""
    band = classify_probability_band(probability, bands)
    if band is None:
        return (
            {
                "id": "unknown",
                "min_probability": 0.0,
                "cap": 1.0,
                "admission": "deny",
            },
            "deny",
            1.0,
        )
    band_id = str(band.get("id") or "unknown")
    admission = str(band.get("admission") or "").strip().lower()
    if admission not in ADMISSION_VALUES:
        admission = "deny" if band_id == "below_breakeven" else "allow"
    cap = float(band.get("cap", 1.0) or 1.0)
    return dict(band), admission, cap


def select_candidate_playbook(
    row: Mapping[str, Any],
    playbooks: Sequence[Mapping[str, Any]],
) -> Tuple[Optional[Mapping[str, Any]], List[str]]:
    """Pick the first priority-ordered playbook matching DNA and predicate."""
    matched_ids: List[str] = []
    primary: Optional[Mapping[str, Any]] = None
    for playbook in playbooks:
        if not match_playbook_dna(row, playbook):
            continue
        if not match_predicate(row, playbook.get("match")):
            continue
        matched_ids.append(str(playbook.get("id")))
        if primary is None:
            primary = playbook
    return primary, matched_ids


def evaluate_candidate_vetoes(
    row: Mapping[str, Any],
    playbook: Mapping[str, Any],
    *,
    global_vetoes: Sequence[Mapping[str, Any]] = (),
    policy_vetoes: Sequence[Mapping[str, Any]] = (),
) -> Tuple[List[str], List[str], List[str]]:
    """Return ``(global_hits, playbook_hits, policy_hits)`` for the candidate."""
    return (
        list(evaluate_vetoes(row, global_vetoes)),
        list(evaluate_vetoes(row, playbook.get("vetoes") or ())),
        list(evaluate_vetoes(row, policy_vetoes)),
    )


def profile_probability_from_total(
    total_score: int,
    total_max: int,
    playbook_id: str,
    profile_calibration: Optional[Mapping[str, Any]],
    scorecard: Mapping[str, Any],
) -> Tuple[Optional[float], int, int]:
    """Return ``(probability, effective_score, offset)`` via shared scorecard helpers."""
    playbook = {"id": str(playbook_id)}
    offset = family_offset_v2(playbook, profile_calibration)
    effective = effective_score_v2(
        int(total_score), int(total_max), playbook, profile_calibration
    )
    probability = calibration_probability_v2(
        effective, scorecard, profile_calibration
    )
    return probability, int(effective), int(offset)


def evaluate_candidate(
    row: Mapping[str, Any],
    playbook: Mapping[str, Any],
    scorecard: Mapping[str, Any],
    profile_calibration: Optional[Mapping[str, Any]],
    bands: Sequence[Mapping[str, Any]],
    *,
    payout: Optional[float] = None,
) -> Dict[str, Any]:
    """Shared score -> probability -> canonical band decision result."""
    scored = score_candidate_v2(
        row, playbook, scorecard, profile_calibration
    )
    probability = scored.get("probability")
    band, admission, cap = resolve_candidate_band(probability, bands)
    result = dict(scored)
    result.update(
        {
            "band": band,
            "band_id": str(band.get("id") or "unknown"),
            "admission": admission,
            "band_cap": cap,
            "probability": None
            if probability is None
            else round(float(probability), 6),
        }
    )
    if payout is not None and probability is not None:
        result["expected_value"] = round(
            float(probability) * (1.0 + float(payout)) - 1.0, 6
        )
    return result


def cooldown_key(event_id: Any, trigger_level: Any) -> Tuple[int, str]:
    return (int(event_id or 0), str(trigger_level or ""))


def cooldown_active(
    timestamp: float,
    last_key: Mapping[Tuple[int, str], float],
    *,
    event_id: Any,
    trigger_level: Any,
    cooldown_seconds: float,
) -> bool:
    previous = last_key.get(cooldown_key(event_id, trigger_level))
    return previous is not None and (
        float(timestamp) - float(previous) < float(cooldown_seconds)
    )


__all__ = [
    "ADMISSION_VALUES",
    "OPEN_TRADE_SECONDS",
    "classify_probability_band",
    "cooldown_active",
    "cooldown_key",
    "evaluate_candidate",
    "evaluate_candidate_vetoes",
    "probability_admission",
    "profile_probability_from_total",
    "resolve_candidate_band",
    "select_candidate_playbook",
    "sorted_probability_bands",
]
