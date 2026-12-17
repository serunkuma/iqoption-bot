"""Canonical v5 causal feature registry shared by offline replay and live serving.

The v5 feature row is assembled from the same trigger-time objects for both
offline dataset construction and runtime inference:

- candidate identity (event, reading, side, trigger level)
- event/auction geometry from ``EventFeatureBuilder``
- pre-trigger 5-tick path features from the context card path block
- context-card qualitative/structural sections (auction state, structure,
  volatility, location, session)
- the causal 180s pre-trigger tick walk and its direction-aware evidence
- deterministic structural playbook/scorecard features from the neutral v2
  bundle/matcher policy (no manual profile calibration, no model probability)

Missing values stay ``None``.  Training stores discovery medians in package
metadata and serving applies the same medians; explicit availability and
optional-feature missing indicators are also included.

Every numeric feature is quantized to 10 decimal places with negative zero
normalised, so offline and live feature mappings compare byte-for-byte when
serialized with sorted keys.
"""

from __future__ import annotations

import math
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

from .decision import EvidenceCaps, compute_evidence
from .feature_schema import FEATURE_NAMES, OPTIONAL_FEATURES
from .path_features import IDENTITY_FEATURES, PATH_FEATURES

V5_FEATURE_SCHEMA_VERSION = "v5.0.0"
V5_FEATURE_BLOCKS: Tuple[str, ...] = (
    "identity",
    "event_auction",
    "path",
    "context_card",
    "tick_walk",
    "playbook",
)

PLAYBOOK_FAMILY_IDS: Tuple[str, ...] = (
    "pb-e1-rotation-responsive-fade",
    "pb-e1-continuation-initiative-breakout",
    "pb-e2-rotation-failed-breakout-reversal",
    "pb-e2-continuation-edge-reentry-bounce",
    "pb-e3-rotation-poc-rotation",
    "pb-e3-continuation-centre-break",
    "pb-e4-rotation-liquidity-sweep-reversal",
    "pb-e4-continuation-sweep-continuation",
    "pb-e5-rotation-macro-extreme-fade",
    "pb-e5-continuation-macro-breakout",
)
SCORECARD_AXIS_IDS: Tuple[str, ...] = (
    "context",
    "trigger",
    "structure",
    "volatility_session",
    "path_180s",
)
SESSION_PHASES: Tuple[str, ...] = (
    "closed",
    "pre_close",
    "open",
    "first_hour",
    "midday",
    "close",
    "unknown",
)
AUCTION_LABELS: Tuple[str, ...] = (
    "balance",
    "probe",
    "acceptance",
    "rejection",
    "trend",
    "unclear",
)
VOLATILITY_STATES: Tuple[str, ...] = (
    "dead",
    "active",
    "expanding",
    "contracting",
    "stable",
    "unclear",
)
SHORT_TERM_STATES: Tuple[str, ...] = ("HH/HL", "LH/LL", "mixed", "unclear")
BREAKOUT_STATES: Tuple[str, ...] = (
    "none",
    "breaking_up",
    "breaking_down",
    "failed_up",
    "failed_down",
)
LOCATION_POSITIONS: Tuple[str, ...] = (
    "above_value",
    "inside_value",
    "below_value",
    "unclear",
)
PLAYBOOK_DECISIONS: Tuple[str, ...] = (
    "pass",
    "vetoed",
    "watch_shadow",
    "excluded",
    "no_playbook",
    "matcher_error",
)


def _safe_name(value: str) -> str:
    return "".join(ch if ch.isalnum() else "_" for ch in str(value)).strip("_").lower()


def _q(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        if isinstance(value, bool):
            return 1.0 if value else 0.0
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    number = round(number, 10)
    if number == 0.0:
        return 0.0
    return number


def _one_hot(prefix: str, value: Any, choices: Sequence[str]) -> Dict[str, Optional[float]]:
    text = str(value or "")
    return {
        f"{prefix}_{_safe_name(choice)}": 1.0 if text == choice else 0.0
        for choice in choices
    }


def _names() -> Tuple[str, ...]:
    names: list[str] = []
    # 1. identity
    names.extend(IDENTITY_FEATURES)
    # 2. event/auction geometry
    names.extend(f"event_{name}" for name in FEATURE_NAMES)
    names.extend(f"event_missing_{name}" for name in sorted(OPTIONAL_FEATURES))
    # 3. pre-trigger path
    names.append("path_available")
    names.extend(PATH_FEATURES)
    # 4. context card sections
    names.append("cc_location_available")
    names.extend(f"cc_position_{_safe_name(item)}" for item in LOCATION_POSITIONS)
    names.append("cc_auction_available")
    names.extend(f"cc_auction_label_{_safe_name(item)}" for item in AUCTION_LABELS)
    names.append("cc_structure_available")
    names.extend(
        f"cc_structure_short_term_{_safe_name(item)}" for item in SHORT_TERM_STATES
    )
    names.extend(f"cc_breakout_{_safe_name(item)}" for item in BREAKOUT_STATES)
    names.append("cc_failed_breakout")
    names.append("cc_one_hour_ready")
    names.append("cc_one_hour_break_direction")
    names.append("cc_volatility_available")
    names.extend(
        f"cc_volatility_state_{_safe_name(item)}" for item in VOLATILITY_STATES
    )
    names.append("cc_volatility_recent_range_ratio")
    names.append("cc_session_available")
    names.append("cc_session_schedule_available")
    names.append("cc_session_is_open")
    names.append("cc_session_entry_allowed")
    names.append("cc_minutes_since_open")
    names.append("cc_minutes_to_close")
    names.extend(f"cc_session_phase_{_safe_name(item)}" for item in SESSION_PHASES)
    # 5. tick walk 180s
    names.extend(
        [
            "walk_available",
            "walk_tick_count",
            "walk_tick_density_per_second",
            "walk_coverage_seconds",
            "walk_net_move_atr3",
            "walk_net_move_atr7",
            "walk_abs_net_move_atr3",
            "walk_range_position",
            "walk_trend_persistence",
            "walk_final_30s_impulse_atr3",
            "walk_max_favorable_excursion_atr3",
            "walk_max_adverse_excursion_atr3",
            "walk_aligned_with_side",
            "walk_against_side",
            "walk_evidence_alignment",
            "walk_evidence_persistence",
            "walk_evidence_footprint",
        ]
    )
    # 6. structural playbook/scorecard features (neutral bundle/policy only)
    names.extend(["playbook_matched_any", "playbook_match_count"])
    for family_id in PLAYBOOK_FAMILY_IDS:
        safe = _safe_name(family_id)
        names.append(f"playbook_primary_{safe}")
        names.append(f"playbook_matched_{safe}")
    names.append("playbook_scorecard_available")
    names.extend(f"playbook_axis_{axis_id}" for axis_id in SCORECARD_AXIS_IDS)
    names.append("playbook_total_score")
    names.append("playbook_veto_count")
    names.extend(
        f"playbook_decision_{decision}" for decision in PLAYBOOK_DECISIONS
    )
    # Preserve insertion order while guaranteeing uniqueness.
    return tuple(dict.fromkeys(names))


V5_FEATURE_NAMES: Tuple[str, ...] = _names()
V5_FEATURE_NAME_SET = frozenset(V5_FEATURE_NAMES)


def _default_repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _resolve_playbook_root(repo_root: Optional[Path | str]) -> Path:
    if repo_root is not None:
        candidate = Path(repo_root)
        if (candidate / "config" / "playbooks" / "v2" / "manifest.json").is_file():
            return candidate
    return _default_repo_root()


@lru_cache(maxsize=8)
def _structural_matcher(root_text: str):
    from .playbook_matcher import PlaybookMatcher, load_bundle, load_matcher_policy

    root = Path(root_text)
    bundle = load_bundle("v2", repo_root=root)
    policy = load_matcher_policy(repo_root=root)
    return PlaybookMatcher(
        bundle,
        policy,
        allow_statuses=("production",),
        default_payout=0.86,
        mode="shadow",
    )


def structural_playbook_decision(
    candidate: Mapping[str, Any],
    card: Optional[Mapping[str, Any]],
    *,
    repo_root: Optional[Path | str] = None,
) -> Optional[Mapping[str, Any]]:
    """Evaluate only the deterministic structural playbook decision."""
    try:
        root = _resolve_playbook_root(repo_root)
        matcher = _structural_matcher(str(root))
        return matcher.evaluate(candidate, card)
    except Exception:
        return None


def playbook_context_metadata(
    *, repo_root: Optional[Path | str] = None
) -> Dict[str, Any]:
    """Pin the neutral playbook bundle/policy hashes used by v5 features."""
    try:
        root = _resolve_playbook_root(repo_root)
        matcher = _structural_matcher(str(root))
        return {
            "bundle_version": matcher.bundle.version,
            "playbook_sha256": matcher.bundle.playbook_sha256,
            "scorecard_sha256": matcher.bundle.scorecard_sha256,
            "bands_sha256": matcher.bundle.bands_sha256,
            "policy_sha256": matcher.policy.sha256,
            "policy_id": matcher.policy.policy_id,
            "policy_version": matcher.policy.policy_version,
        }
    except Exception:
        return {}


def _playbook_features(
    candidate: Mapping[str, Any],
    card: Optional[Mapping[str, Any]],
    *,
    decision: Optional[Mapping[str, Any]] = None,
    repo_root: Optional[Path | str] = None,
) -> Dict[str, Optional[float]]:
    if decision is None:
        decision = structural_playbook_decision(
            candidate, card, repo_root=repo_root
        )
    values: Dict[str, Optional[float]] = {
        "playbook_matched_any": 0.0,
        "playbook_match_count": 0.0,
    }
    for family_id in PLAYBOOK_FAMILY_IDS:
        safe = _safe_name(family_id)
        values[f"playbook_primary_{safe}"] = 0.0
        values[f"playbook_matched_{safe}"] = 0.0
    values["playbook_scorecard_available"] = 0.0
    for axis_id in SCORECARD_AXIS_IDS:
        values[f"playbook_axis_{axis_id}"] = None
    values["playbook_total_score"] = None
    values["playbook_veto_count"] = 0.0
    for decision_name in PLAYBOOK_DECISIONS:
        values[f"playbook_decision_{decision_name}"] = 0.0
    if not isinstance(decision, Mapping):
        return values

    matched = [str(item) for item in (decision.get("matched_playbook_ids") or [])]
    primary = str(decision.get("playbook_id") or "")
    values["playbook_matched_any"] = 1.0 if matched or primary else 0.0
    values["playbook_match_count"] = float(len(matched) if matched else (1 if primary else 0))
    for family_id in PLAYBOOK_FAMILY_IDS:
        safe = _safe_name(family_id)
        values[f"playbook_matched_{safe}"] = (
            1.0 if family_id in matched or family_id == primary else 0.0
        )
        values[f"playbook_primary_{safe}"] = 1.0 if family_id == primary else 0.0

    scorecard = decision.get("scorecard")
    if isinstance(scorecard, Mapping):
        values["playbook_scorecard_available"] = 1.0
        axes = scorecard.get("axes") or {}
        for axis_id in SCORECARD_AXIS_IDS:
            axis = axes.get(axis_id) if isinstance(axes, Mapping) else None
            if isinstance(axis, Mapping):
                values[f"playbook_axis_{axis_id}"] = _q(axis.get("score"))
        values["playbook_total_score"] = _q(scorecard.get("total_score"))
    values["playbook_veto_count"] = float(len(decision.get("vetoes") or []))
    decision_name = str(decision.get("decision") or "")
    if decision_name in PLAYBOOK_DECISIONS:
        values[f"playbook_decision_{decision_name}"] = 1.0
    return values


def build_v5_features(
    *,
    event: Any,
    reading: str,
    direction: str,
    card: Optional[Mapping[str, Any]],
    playbook_decision: Optional[Mapping[str, Any]] = None,
    repo_root: Optional[Path | str] = None,
) -> Dict[str, Optional[float]]:
    """Build one complete canonical v5 feature mapping at trigger time."""
    card = card if isinstance(card, Mapping) else {}
    features: Dict[str, Optional[float]] = {}

    # 1. Candidate identity.
    event_id = int(getattr(event, "event_id", 0) or 0)
    for candidate_event_id in (1, 2, 3, 4, 5):
        features[f"event_id_{candidate_event_id}"] = (
            1.0 if event_id == candidate_event_id else 0.0
        )
    features["reading_rotation"] = 1.0 if str(reading) == "rotation" else 0.0
    features["reading_continuation"] = 1.0 if str(reading) == "continuation" else 0.0
    direction_upper = str(direction or "").upper()
    features["side_call"] = 1.0 if direction_upper == "CALL" else 0.0
    features["side_put"] = 1.0 if direction_upper == "PUT" else 0.0
    trigger_level = str(getattr(event, "trigger_level", "") or "")
    for name in (
        "vah_3",
        "val_3",
        "poc_3",
        "high_3",
        "low_3",
        "high_7",
        "low_7",
    ):
        features[f"trigger_{name}"] = 1.0 if trigger_level == name else 0.0

    # 2. Event/auction geometry.
    event_features = dict(getattr(event, "features", None) or {})
    for name in FEATURE_NAMES:
        features[f"event_{name}"] = _q(event_features.get(name))
    for name in sorted(OPTIONAL_FEATURES):
        features[f"event_missing_{name}"] = (
            1.0 if name not in event_features or event_features.get(name) is None else 0.0
        )

    # 3. Pre-trigger path (card path block; identity is already above).
    path = card.get("path") if isinstance(card.get("path"), Mapping) else {}
    path_features = path.get("features") if isinstance(path.get("features"), Mapping) else {}
    features["path_available"] = 1.0 if bool(path.get("available")) else 0.0
    for name in PATH_FEATURES:
        features[name] = _q(path_features.get(name)) if path.get("available") else None

    # 4. Context-card qualitative/structural sections.
    location = card.get("location") if isinstance(card.get("location"), Mapping) else {}
    features["cc_location_available"] = 1.0 if bool(location.get("available")) else 0.0
    features.update(
        _one_hot(
            "cc_position",
            location.get("position_vs_value"),
            LOCATION_POSITIONS,
        )
    )
    auction = card.get("auction_state") if isinstance(card.get("auction_state"), Mapping) else {}
    features["cc_auction_available"] = 1.0 if bool(auction.get("available")) else 0.0
    features.update(
        _one_hot(
            "cc_auction_label",
            auction.get("label"),
            AUCTION_LABELS,
        )
    )
    structure = card.get("structure") if isinstance(card.get("structure"), Mapping) else {}
    features["cc_structure_available"] = (
        1.0 if bool(structure.get("available")) else 0.0
    )
    features.update(
        _one_hot(
            "cc_structure_short_term",
            structure.get("short_term"),
            SHORT_TERM_STATES,
        )
    )
    features.update(
        _one_hot(
            "cc_breakout",
            structure.get("breakout_state"),
            BREAKOUT_STATES,
        )
    )
    features["cc_failed_breakout"] = (
        1.0 if bool(structure.get("failed_breakout")) else 0.0
    )
    one_hour = (
        structure.get("one_hour")
        if isinstance(structure.get("one_hour"), Mapping)
        else {}
    )
    features["cc_one_hour_ready"] = 1.0 if bool(one_hour.get("ready")) else 0.0
    features["cc_one_hour_break_direction"] = _q(one_hour.get("break_direction"))
    volatility = (
        card.get("volatility") if isinstance(card.get("volatility"), Mapping) else {}
    )
    features["cc_volatility_available"] = (
        1.0 if bool(volatility.get("available")) else 0.0
    )
    features.update(
        _one_hot(
            "cc_volatility_state",
            volatility.get("state"),
            VOLATILITY_STATES,
        )
    )
    features["cc_volatility_recent_range_ratio"] = _q(
        volatility.get("recent_range_ratio")
    )
    session = card.get("session") if isinstance(card.get("session"), Mapping) else {}
    features["cc_session_available"] = 1.0 if bool(session.get("available")) else 0.0
    features["cc_session_schedule_available"] = (
        1.0 if bool(session.get("schedule_available")) else 0.0
    )
    features["cc_session_is_open"] = _q(session.get("is_open"))
    features["cc_session_entry_allowed"] = _q(session.get("entry_allowed"))
    features["cc_minutes_since_open"] = _q(session.get("minutes_since_open"))
    features["cc_minutes_to_close"] = _q(session.get("minutes_to_close"))
    features.update(
        _one_hot(
            "cc_session_phase",
            session.get("phase"),
            SESSION_PHASES,
        )
    )

    # 5. 180s tick walk and direction-aware evidence.
    walk = (
        card.get("tick_walk_180s")
        if isinstance(card.get("tick_walk_180s"), Mapping)
        else {}
    )
    walk_available = bool(walk.get("available"))
    features["walk_available"] = 1.0 if walk_available else 0.0
    walk_fields = {
        "walk_tick_count": "tick_count",
        "walk_tick_density_per_second": "tick_density_per_second",
        "walk_coverage_seconds": "coverage_seconds",
        "walk_net_move_atr3": "net_move_atr3",
        "walk_net_move_atr7": "net_move_atr7",
        "walk_range_position": "range_position",
        "walk_trend_persistence": "trend_persistence",
        "walk_final_30s_impulse_atr3": "final_30s_impulse_atr3",
        "walk_max_favorable_excursion_atr3": "max_favorable_excursion_atr3",
        "walk_max_adverse_excursion_atr3": "max_adverse_excursion_atr3",
    }
    for target, source in walk_fields.items():
        features[target] = _q(walk.get(source)) if walk_available else None
    net_atr3 = _q(walk.get("net_move_atr3")) if walk_available else None
    features["walk_abs_net_move_atr3"] = (
        abs(net_atr3) if net_atr3 is not None else None
    )
    features["walk_aligned_with_side"] = (
        _q(walk.get("aligned_with_side")) if walk_available else None
    )
    features["walk_against_side"] = (
        _q(walk.get("against_side")) if walk_available else None
    )
    side_code = 1 if direction_upper == "CALL" else -1 if direction_upper == "PUT" else 0
    walk_evidence: Dict[str, float] = {}
    if side_code:
        try:
            walk_evidence = compute_evidence(
                event_features,
                str(reading),
                side_code,
                EvidenceCaps(),
                walk=walk,
            )
        except Exception:
            walk_evidence = {}
    for name in ("walk_alignment", "walk_persistence", "walk_footprint"):
        features[f"walk_evidence_{name.removeprefix('walk_')}"] = (
            _q(walk_evidence.get(name)) if walk_available else None
        )

    # 6. Structural playbook/scorecard features.
    timestamp = _q(getattr(event, "timestamp", None))
    candidate = {
        "asset": getattr(event, "asset", ""),
        "timestamp": float(getattr(event, "timestamp", 0.0) or 0.0),
        "entry_price": float(getattr(event, "price", 0.0) or 0.0),
        "event_id": event_id,
        "reading": str(reading),
        "direction": direction_upper,
        "trigger_level": trigger_level,
        "features": event_features,
        "levels": dict(getattr(event, "levels", None) or {}),
    }
    _ = timestamp
    features.update(
        _playbook_features(
            candidate,
            card,
            decision=playbook_decision,
            repo_root=repo_root,
        )
    )

    # Emit exactly the canonical ordered mapping with quantized values.
    return {name: _q(features.get(name)) for name in V5_FEATURE_NAMES}


def canonical_feature_json(features: Mapping[str, Any]) -> str:
    """Canonical JSON bytes-equivalent string used for offline/live parity tests."""
    import json

    payload = {
        name: _q(features.get(name)) for name in V5_FEATURE_NAMES
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


__all__ = [
    "PLAYBOOK_FAMILY_IDS",
    "SCORECARD_AXIS_IDS",
    "V5_FEATURE_BLOCKS",
    "V5_FEATURE_NAMES",
    "V5_FEATURE_NAME_SET",
    "V5_FEATURE_SCHEMA_VERSION",
    "build_v5_features",
    "canonical_feature_json",
    "playbook_context_metadata",
    "structural_playbook_decision",
]
