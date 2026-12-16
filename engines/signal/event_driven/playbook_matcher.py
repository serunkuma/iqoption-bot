"""Runtime playbook matcher, policy overlay, and explainable decision record.

The frozen playbook and scorecard are read-only inputs. Matcher-policy owns
derived discretionary features, extra vetoes, conviction weights, and
probability-band caps. Every input is snapshotted and hashed; a decision is
deterministic and causal (it reads only the trigger-time candidate/card).
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .playbook import (
    BREAKEVEN,
    DEFAULT_PAYOUT,
    evaluate_vetoes,
    match_playbook_dna,
    match_predicate,
)
from .scorecard_v2 import (
    BAND_ID_SET,
    CANONICAL_BAND_IDS,
    band_score_cutoffs,
    score_candidate_v2,
    validate_v2_band_table,
)

MATCHER_DECISION_SCHEMA_VERSION = "2.0.0"
MATCHER_POLICY_SCHEMA_VERSION = "2.0.0"
PLAYBOOK_BUNDLE_SCHEMA_VERSION = "2.0.0"

DEFAULT_MATCHER_POLICY_PATH = Path("config/playbooks/matcher-policy.json")

#: Hard-cut v2 global fallback; the matcher-policy file is the source of truth.
FALLBACK_PROBABILITY_BANDS: Tuple[Dict[str, Any], ...] = (
    {"id": "below_breakeven", "min_probability": 0.0, "cap": 1.0, "admission": "deny"},
    {"id": "edge_low_1", "min_probability": 0.537634, "cap": 1.0, "admission": "allow_fixed"},
    {"id": "edge_low_2", "min_probability": 0.555, "cap": 1.0, "admission": "allow_fixed"},
    {"id": "edge_low_3", "min_probability": 0.570, "cap": 1.0, "admission": "allow_fixed"},
    {"id": "edge_moderate_1", "min_probability": 0.585, "cap": 1.25, "admission": "allow"},
    {"id": "edge_moderate_2", "min_probability": 0.600, "cap": 1.5, "admission": "allow"},
    {"id": "edge_high_1", "min_probability": 0.620, "cap": 1.75, "admission": "allow"},
    {"id": "edge_high_2", "min_probability": 0.650, "cap": 2.0, "admission": "allow"},
)

ADMISSION_VALUES = ("deny", "allow_fixed", "allow")


def sorted_probability_bands(bands: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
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


def probability_bands_for_settings(settings: Any) -> List[Dict[str, Any]]:
    """Resolve the canonical band table from the playbook policy file."""

    playbook_settings = getattr(settings, "playbook", None)
    root = getattr(settings, "repo_root", None)
    policy_path = getattr(playbook_settings, "policy_path", None)
    try:
        policy = load_matcher_policy(policy_path, repo_root=root)
        return sorted_probability_bands(policy.payload.get("probability_bands") or ())
    except Exception:
        return [dict(band) for band in FALLBACK_PROBABILITY_BANDS]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _q(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return round(number, 10)


def _num(value: Any, default: Optional[float] = None) -> Optional[float]:
    number = _q(value)
    return default if number is None else number


def _bool(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "1", "yes"):
            return True
        if text in ("false", "0", "no"):
            return False
        return None
    if isinstance(value, (int, float)):
        return bool(value)
    return None


@dataclass(frozen=True)
class PlaybookBundle:
    version: str
    playbook: Mapping[str, Any]
    scorecard: Mapping[str, Any]
    bands: Mapping[str, Any]
    manifest: Mapping[str, Any]
    playbook_path: Path
    scorecard_path: Path
    bands_path: Path
    playbook_sha256: str
    scorecard_sha256: str
    bands_sha256: str
    scorecard_override: bool = False


@dataclass(frozen=True)
class MatcherPolicy:
    payload: Mapping[str, Any]
    path: Path
    sha256: str

    @property
    def policy_id(self) -> str:
        return str(self.payload.get("policy_id") or "iq-matcher-policy")

    @property
    def policy_version(self) -> str:
        return str(self.payload.get("policy_version") or "2")


def load_bundle(
    version: str = "v2",
    *,
    repo_root: Optional[Path] = None,
    scorecard_path: Optional[Path | str] = None,
) -> PlaybookBundle:
    root = Path(repo_root).resolve() if repo_root is not None else Path(__file__).resolve().parents[3]
    bundle_dir = root / "config" / "playbooks" / version
    manifest_path = bundle_dir / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError(f"missing frozen playbook bundle: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if str(manifest.get("schema_version") or "") != PLAYBOOK_BUNDLE_SCHEMA_VERSION:
        raise ValueError(
            "v2 hard cut requires playbook manifest schema_version "
            f"{PLAYBOOK_BUNDLE_SCHEMA_VERSION!r}; got {manifest.get('schema_version')!r}"
        )
    playbook_path = bundle_dir / "playbook.json"
    default_scorecard = bundle_dir / "scorecard.json"
    bands_path = bundle_dir / "bands.json"
    if (
        not playbook_path.is_file()
        or not default_scorecard.is_file()
        or not bands_path.is_file()
    ):
        raise ValueError(f"incomplete frozen playbook bundle: {bundle_dir}")
    for path, key in (
        (playbook_path, "playbook_sha256"),
        (default_scorecard, "scorecard_sha256"),
        (bands_path, "bands_sha256"),
    ):
        actual = _sha256(path)
        expected = manifest.get(key)
        if actual != expected:
            raise ValueError(
                f"playbook bundle hash mismatch for {path.name}: "
                f"{actual} != {expected}"
            )
    playbook = json.loads(playbook_path.read_text(encoding="utf-8"))
    bands_payload = json.loads(bands_path.read_text(encoding="utf-8"))
    if str(playbook.get("schema_version") or "") != PLAYBOOK_BUNDLE_SCHEMA_VERSION:
        raise ValueError(
            f"playbook.json must be schema {PLAYBOOK_BUNDLE_SCHEMA_VERSION}"
        )
    if str(bands_payload.get("schema_version") or "") != "2.0.0":
        raise ValueError("bands.json must be schema 2.0.0")
    validate_v2_band_table(bands_payload.get("bands") or ())
    override = scorecard_path is not None
    if override:
        resolved = Path(scorecard_path)
        if not resolved.is_absolute():
            resolved = root / resolved
        if not resolved.is_file():
            raise ValueError(f"scorecard override not found: {resolved}")
        scorecard = json.loads(resolved.read_text(encoding="utf-8"))
        scorecard_sha = _sha256(resolved)
    else:
        resolved = default_scorecard
        scorecard = json.loads(default_scorecard.read_text(encoding="utf-8"))
        scorecard_sha = str(manifest.get("scorecard_sha256"))
    if str(scorecard.get("schema_version") or "") != "2.0.0":
        raise ValueError("scorecard.json must be schema 2.0.0")
    shared_calibration = scorecard.get("calibration") or {}
    if isinstance(shared_calibration, Mapping) and shared_calibration.get(
        "probabilities_by_total"
    ):
        raise ValueError(
            "v2 shared scorecard must be neutral: asset-fitted "
            "calibration.probabilities_by_total belongs in the profile"
        )
    for entry in playbook.get("playbooks") or ():
        if str(entry.get("score_offset") or 0) not in ("0", ""):
            raise ValueError(
                "v2 shared playbook must be neutral: asset-fitted score_offset "
                "belongs in the profile calibration"
            )
        if "evidence" in entry or "score_offset_derivation" in entry:
            raise ValueError(
                "v2 shared playbook must be neutral: asset evidence belongs in "
                "research/profile artifacts"
            )
    return PlaybookBundle(
        version=version,
        playbook=playbook,
        scorecard=scorecard,
        bands=bands_payload,
        manifest=manifest,
        playbook_path=playbook_path,
        scorecard_path=resolved,
        bands_path=bands_path,
        playbook_sha256=str(manifest.get("playbook_sha256")),
        scorecard_sha256=scorecard_sha,
        bands_sha256=str(manifest.get("bands_sha256")),
        scorecard_override=override,
    )


def load_matcher_policy(
    path: Optional[Path | str] = None,
    *,
    repo_root: Optional[Path] = None,
) -> MatcherPolicy:
    root = Path(repo_root).resolve() if repo_root is not None else Path(__file__).resolve().parents[3]
    resolved = Path(path) if path is not None else DEFAULT_MATCHER_POLICY_PATH
    if not resolved.is_absolute():
        resolved = root / resolved
    if not resolved.is_file():
        raise ValueError(f"missing matcher policy: {resolved}")
    payload = json.loads(resolved.read_text(encoding="utf-8"))
    if not isinstance(payload, Mapping):
        raise ValueError("matcher policy must be a JSON object")
    if str(payload.get("schema_version") or "") != MATCHER_POLICY_SCHEMA_VERSION:
        raise ValueError(
            "unsupported matcher policy schema_version: "
            f"{payload.get('schema_version')!r}; v2 hard cut requires "
            f"{MATCHER_POLICY_SCHEMA_VERSION!r}"
        )
    _validate_policy(payload)
    return MatcherPolicy(payload=payload, path=resolved, sha256=_sha256(resolved))


def _validate_policy(payload: Mapping[str, Any]) -> None:
    bands = payload.get("probability_bands")
    if not isinstance(bands, list) or not bands:
        raise ValueError("matcher policy probability_bands must be a non-empty list")
    normalized_bands = validate_v2_band_table(bands)
    if list(band["id"] for band in normalized_bands) != list(CANONICAL_BAND_IDS):
        raise ValueError(
            "matcher policy probability_bands must be the canonical 8-band table"
        )
    for key in ("conviction_weights", "sizing_axis_weights"):
        weights = payload.get(key)
        if not isinstance(weights, Mapping) or not weights:
            raise ValueError(f"matcher policy {key} must be a non-empty object")
        if key == "sizing_axis_weights" and "risk_expectancy" in weights:
            raise ValueError(
                "matcher policy sizing_axis_weights must not include risk_expectancy in v2"
            )
        for name, value in weights.items():
            number = _num(value)
            if number is None or number < 0:
                raise ValueError(f"matcher policy {key}.{name} must be non-negative")
    action = str(
        payload.get("model_manual_disagreement_action") or "flag"
    ).strip().lower()
    if action not in ("flag", "veto"):
        raise ValueError(
            "matcher policy model_manual_disagreement_action must be 'flag' or 'veto'"
        )


def flatten_candidate(
    candidate: Mapping[str, Any],
    card: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Flatten a live candidate + context card into the playbook row shape."""
    card = card or {}
    inner = card.get("candidate") if isinstance(card.get("candidate"), Mapping) else {}
    merged_candidate = {**inner, **dict(candidate or {})}
    row: Dict[str, Any] = {
        "asset": merged_candidate.get("asset"),
        "timestamp": _q(merged_candidate.get("timestamp")),
        "event_id": merged_candidate.get("event_id"),
        "reading": str(merged_candidate.get("reading") or "").lower() or None,
        "direction": str(merged_candidate.get("direction") or "").upper() or None,
        "trigger_level": merged_candidate.get("trigger_level"),
        "entry_price": _q(merged_candidate.get("entry_price")),
        "context_card_schema_version": card.get("schema_version"),
        "policy_version": card.get("policy_version"),
        "news_window": bool(
            merged_candidate.get("news_window")
            or card.get("news_window")
            or (merged_candidate.get("session") or {}).get("news_window")
            or (card.get("session") or {}).get("news_window")
        ),
    }
    for key in ("event_id", "reading", "direction", "trigger_level"):
        if row.get(key) is None:
            row[key] = inner.get(key)
    if isinstance(merged_candidate.get("features"), Mapping):
        for key, value in merged_candidate["features"].items():
            number = _q(value)
            if number is not None:
                row[f"event_feature.{key}"] = number
    if isinstance(merged_candidate.get("levels"), Mapping):
        for key, value in merged_candidate["levels"].items():
            number = _q(value)
            if number is not None:
                row[f"event_level.{key}"] = number

    location = card.get("location") or {}
    row["location.available"] = bool(location.get("available"))
    row["location.position_vs_value"] = location.get("position_vs_value")
    row["location.zone_3"] = _q(location.get("zone_3"))
    row["location.outside_value_atr"] = _q(location.get("outside_value_atr"))
    row["location.range_pos_8"] = _q(location.get("range_pos_8"))
    row["location.trigger_level"] = location.get("trigger_level")
    row["location.at_level_json"] = json.dumps(
        location.get("at_level") or [], separators=(",", ":"), sort_keys=True, default=str
    )
    for key, value in (location.get("distances_atr") or {}).items():
        row[f"location.distances_atr.{key}"] = _q(value)
    for key, value in (location.get("distances") or {}).items():
        row[f"location.distances.{key}"] = _q(value)
    for key in ("poc_3", "vah_3", "val_3", "high_3", "low_3", "high_7", "low_7", "atr_7"):
        number = _q((location.get("levels") or {}).get(key))
        if number is not None:
            row[f"location.level.{key}"] = number

    auction = card.get("auction_state") or {}
    row["auction_state.available"] = bool(auction.get("available"))
    row["auction_state.label"] = auction.get("label")
    row["auction_state.rule_id"] = auction.get("rule_id")
    row["auction_state.explanation"] = auction.get("explanation")
    for key, value in (auction.get("evidence") or {}).items():
        number = _q(value)
        if number is not None:
            row[f"auction_state.evidence.{key}"] = number

    structure = card.get("structure") or {}
    row["structure.available"] = bool(structure.get("available"))
    row["structure.short_term"] = structure.get("short_term")
    row["structure.breakout_state"] = structure.get("breakout_state")
    row["structure.failed_breakout"] = bool(structure.get("failed_breakout"))
    row["structure.rule_id"] = structure.get("rule_id")
    row["structure.breakout_rule_id"] = structure.get("breakout_rule_id")
    row["structure.poc_migration_3v7"] = _q(structure.get("poc_migration_3v7"))
    row["structure.va_overlap_3v7"] = _q(structure.get("va_overlap_3v7"))
    one_hour = structure.get("one_hour") or {}
    row["structure.one_hour.ready"] = bool(one_hour.get("ready"))
    row["structure.one_hour.break_state"] = one_hour.get("break_state")
    row["structure.one_hour.break_direction"] = one_hour.get("break_direction")
    row["structure.one_hour.source"] = one_hour.get("source")

    volatility = card.get("volatility") or {}
    row["volatility.available"] = bool(volatility.get("available"))
    row["volatility.state"] = volatility.get("state")
    row["volatility.rule_id"] = volatility.get("rule_id")
    for key in (
        "atr_7",
        "atr_7_pct_price",
        "range_3_atr",
        "recent_range_ratio",
        "recent_tr_avg",
        "prior_tr_avg",
    ):
        row[f"volatility.{key}"] = _q(volatility.get(key))

    path = card.get("path") or {}
    row["path.available"] = bool(path.get("available"))
    row["path.schema_version"] = path.get("schema_version")
    row["path.path_ticks_used"] = path.get("path_ticks_used")
    for key, value in (path.get("features") or {}).items():
        number = _q(value)
        if number is not None:
            row[f"path_feature.{key}"] = number

    walk = card.get("tick_walk_180s") or {}
    row["tick_walk_180s.available"] = bool(walk.get("available"))
    row["tick_walk_180s.window_seconds"] = walk.get("window_seconds")
    for key in (
        "tick_count",
        "tick_density_per_second",
        "start_price",
        "end_price",
        "net_move_points",
        "net_move_atr3",
        "high",
        "low",
        "range",
        "range_position",
        "trend_persistence",
        "final_30s_impulse_points",
        "final_30s_impulse_atr3",
        "max_favorable_excursion_points",
        "max_adverse_excursion_points",
        "max_favorable_excursion_atr3",
        "max_adverse_excursion_atr3",
        "coverage_seconds",
    ):
        value = walk.get(key)
        if isinstance(value, bool) or value is None or isinstance(value, str):
            row[f"tick_walk_180s.{key}"] = value
        else:
            row[f"tick_walk_180s.{key}"] = _q(value)
    row["tick_walk_180s.trend_label"] = walk.get("trend_label")
    row["tick_walk_180s.aligned_with_side"] = walk.get("aligned_with_side")
    row["tick_walk_180s.against_side"] = walk.get("against_side")
    net_atr = _q(walk.get("net_move_atr3"))
    row["tick_walk_180s.abs_net_move_atr3"] = abs(net_atr) if net_atr is not None else None

    session = card.get("session") or {}
    row["session.available"] = bool(session.get("available"))
    row["session.phase"] = session.get("phase")
    row["session.rule_id"] = session.get("rule_id")
    row["session.schedule_available"] = bool(session.get("schedule_available"))
    row["session.is_open"] = session.get("is_open")
    row["session.entry_allowed"] = session.get("entry_allowed")
    row["session.minutes_since_open"] = _q(session.get("minutes_since_open"))
    row["session.minutes_to_close"] = _q(session.get("minutes_to_close"))
    row["session.weekday"] = session.get("weekday")
    row["session.local"] = session.get("local")
    return row


def derive_policy_features(
    row: Mapping[str, Any],
    policy: MatcherPolicy,
) -> Dict[str, Any]:
    """Derive matcher-policy discretionary features without editing the card."""
    cfg = dict(policy.payload.get("discretionary") or {})
    trend_threshold = float(cfg.get("trend_net_move_atr3", 0.5))
    strong_threshold = float(cfg.get("strong_trend_net_move_atr3", 1.0))
    always_threshold = float(cfg.get("always_in_net_move_atr3", 0.75))
    net = _num(row.get("tick_walk_180s.net_move_atr3")) or 0.0
    abs_net = abs(net)
    walk_available = bool(row.get("tick_walk_180s.available"))
    persistence = _num(row.get("tick_walk_180s.trend_persistence")) or 0.0
    against = bool(row.get("tick_walk_180s.against_side"))
    aligned = bool(row.get("tick_walk_180s.aligned_with_side"))
    reading = str(row.get("reading") or "").lower()
    auction = str(row.get("auction_state.label") or "unclear").lower()
    short_term = str(row.get("structure.short_term") or "mixed")
    failed = bool(row.get("structure.failed_breakout"))
    location = str(row.get("location.position_vs_value") or "")
    range_pos = _num(row.get("location.range_pos_8"))

    if not walk_available:
        trend_vs_range = "unknown"
    elif abs_net >= trend_threshold and (aligned or persistence >= 0.35):
        trend_vs_range = "trend"
    elif abs_net < trend_threshold and short_term == "mixed":
        trend_vs_range = "range"
    else:
        trend_vs_range = "transition"

    if walk_available and abs_net >= always_threshold and persistence >= 0.25:
        always_in = "long" if net > 0 else "short"
    else:
        always_in = "neutral"

    countertrend_risk = bool(
        reading == "rotation"
        and walk_available
        and (
            (against and abs_net >= strong_threshold)
            or (trend_vs_range == "trend" and not (auction in ("rejection", "balance")))
        )
    )
    wave_ok = bool(
        (reading == "rotation" and auction in ("balance", "rejection", "probe", "trend"))
        or (
            reading == "continuation"
            and auction in ("trend", "acceptance", "probe", "rejection")
        )
    )
    ripple_present = bool(row.get("path.available")) or bool(
        row.get("tick_walk_180s.available")
    )
    alignment = 1.0
    if not ripple_present:
        alignment -= 0.35
    if not wave_ok:
        alignment -= 0.25
    if countertrend_risk:
        alignment -= 0.35
    if failed and reading == "continuation":
        alignment -= 0.35
    if trend_vs_range == "range" and reading == "continuation":
        alignment -= 0.2
    if trend_vs_range == "trend" and reading == "rotation" and not (
        auction in ("balance", "rejection") or failed
    ):
        alignment -= 0.2
    alignment = max(0.0, min(1.0, alignment))

    invalidation_clarity = 0.0
    if bool(row.get("location.available")):
        invalidation_clarity += 0.4
    if row.get("trigger_level"):
        invalidation_clarity += 0.2
    if walk_available:
        invalidation_clarity += 0.2
    if not failed:
        invalidation_clarity += 0.2
    invalidation_clarity = max(0.0, min(1.0, invalidation_clarity))

    range_low = float((cfg.get("middle_of_range") or {}).get("range_pos_low", 0.25))
    range_high = float((cfg.get("middle_of_range") or {}).get("range_pos_high", 0.75))
    middle = bool(
        bool(row.get("location.available"))
        and range_pos is not None
        and range_low <= range_pos <= range_high
        and abs_net < float((cfg.get("middle_of_range") or {}).get("abs_net_move_atr3_below", 0.5))
        and not failed
        and auction not in ("rejection", "balance")
    )
    reading_appropriate = bool(
        (reading == "rotation" and auction in ("balance", "rejection"))
        or (reading == "continuation" and auction in ("trend", "acceptance", "probe"))
        or (reading == "rotation" and trend_vs_range != "trend")
    )
    return {
        "derived.trend_vs_range": trend_vs_range,
        "derived.always_in": always_in,
        "derived.countertrend_risk": countertrend_risk,
        "derived.tide_wave_ripple_alignment": round(alignment, 6),
        "derived.invalidation_clarity": round(invalidation_clarity, 6),
        "derived.middle_of_range_no_invalidation": middle,
        "derived.reading_appropriate": reading_appropriate,
        "derived.location": location,
        "derived.tide": (
            "up" if net > 0 else "down" if net < 0 else "flat"
        ) if walk_available else "unknown",
        "derived.wave": "trend" if trend_vs_range == "trend" else "range" if trend_vs_range == "range" else "transition",
        "derived.ripple": "aligned" if (aligned and not against) else "against" if against else "unknown",
        "derived.model_disagreement": False,
        "derived.model_disagreement_flag": False,
        "derived.model_disagreement_action": str(
            policy.payload.get("model_manual_disagreement_action") or "flag"
        ),
    }


class PlaybookMatcher:
    """Static, deterministic matcher bound to one frozen bundle and policy snapshot."""

    def __init__(
        self,
        bundle: PlaybookBundle,
        policy: MatcherPolicy,
        *,
        allow_statuses: Sequence[str] = ("production",),
        default_payout: float = DEFAULT_PAYOUT,
        mode: str = "shadow",
        profile_calibration: Optional[Mapping[str, Any]] = None,
        probability_bands: Optional[Sequence[Mapping[str, Any]]] = None,
    ) -> None:
        self.bundle = bundle
        self.policy = policy
        self.allow_statuses = tuple(str(item).lower() for item in allow_statuses)
        self.default_payout = float(default_payout)
        self.mode = str(mode).lower()
        self.playbooks: List[Dict[str, Any]] = sorted(
            list(bundle.playbook.get("playbooks") or []),
            key=lambda item: (int(item.get("priority", 999) or 999), str(item.get("id") or "")),
        )
        self.global_vetoes = list(bundle.playbook.get("global_vetoes") or [])
        self.policy_vetoes = list(policy.payload.get("vetoes") or [])
        self.profile_calibration: Dict[str, Any] = (
            dict(profile_calibration) if isinstance(profile_calibration, Mapping) else {}
        )
        if probability_bands:
            self.bands = validate_v2_band_table(probability_bands)
        else:
            self.bands = validate_v2_band_table(
                policy.payload.get("probability_bands") or ()
            )
        self.policy_meta = {
            "policy_id": policy.policy_id,
            "policy_version": policy.policy_version,
            "policy_sha256": policy.sha256,
            "bundle_version": bundle.version,
            "playbook_id": str(bundle.playbook.get("playbook_id") or ""),
            "playbook_version": str(bundle.playbook.get("version") or bundle.version),
            "playbook_sha256": bundle.playbook_sha256,
            "scorecard_id": str(bundle.scorecard.get("scorecard_id") or ""),
            "scorecard_version": str(
                bundle.scorecard.get("scorecard_version") or bundle.version
            ),
            "scorecard_sha256": bundle.scorecard_sha256,
            "scorecard_override": bundle.scorecard_override,
            "bands_id": str(bundle.bands.get("bands_id") or "iq-probability-bands"),
            "bands_version": str(bundle.bands.get("version") or "v2"),
            "bands_sha256": bundle.bands_sha256,
            "bundle_id": str(bundle.playbook.get("playbook_id") or ""),
            "profile_calibration_id": self.profile_calibration.get("calibration_id"),
            "profile_calibration_sha256": self.profile_calibration.get(
                "calibration_sha256"
            ),
            "profile_calibration_asset": self.profile_calibration.get(
                "fitted_on_asset"
            ),
        }

    @classmethod
    def from_settings(
        cls,
        settings: Any,
        *,
        profile_calibration: Optional[Mapping[str, Any]] = None,
        probability_bands: Optional[Sequence[Mapping[str, Any]]] = None,
    ) -> Optional["PlaybookMatcher"]:
        playbook_settings = getattr(settings, "playbook", None)
        if playbook_settings is None or not getattr(playbook_settings, "enabled", False):
            return None
        root = getattr(settings, "repo_root", None)
        policy = load_matcher_policy(
            getattr(playbook_settings, "policy_path", None), repo_root=root
        )
        bundle = load_bundle(
            str(getattr(playbook_settings, "version", "v2")),
            repo_root=root,
            scorecard_path=getattr(playbook_settings, "scorecard_path", None),
        )
        return cls(
            bundle,
            policy,
            allow_statuses=getattr(playbook_settings, "allow_statuses", ("production",)),
            default_payout=float(
                getattr(getattr(settings, "execution", None), "payout", None)
                or DEFAULT_PAYOUT
            ),
            mode=str(getattr(playbook_settings, "mode", "shadow")),
            profile_calibration=profile_calibration,
            probability_bands=probability_bands,
        )

    def _select_playbook(
        self, row: Mapping[str, Any]
    ) -> Tuple[Optional[Mapping[str, Any]], List[str], List[str]]:
        matched_ids: List[str] = []
        primary: Optional[Mapping[str, Any]] = None
        for playbook in self.playbooks:
            if not match_playbook_dna(row, playbook):
                continue
            if not match_predicate(row, playbook.get("match")):
                continue
            matched_ids.append(str(playbook.get("id")))
            if primary is None:
                primary = playbook
        return primary, matched_ids, []

    def _probability_band(self, probability: Any) -> Tuple[Dict[str, Any], float]:
        if probability is None:
            return (
                {
                    "id": "unknown",
                    "min_probability": 0.0,
                    "cap": 1.0,
                    "admission": "deny",
                },
                1.0,
            )
        band = classify_probability_band(probability, self.bands)
        if band is None:
            selected: Dict[str, Any] = (
                dict(self.bands[0])
                if self.bands
                else {
                    "id": "unknown",
                    "min_probability": 0.0,
                    "cap": 1.0,
                    "admission": "deny",
                }
            )
            selected["admission"] = "deny"
            return selected, 1.0
        return dict(band), float(band.get("cap", 1.0) or 1.0)

    @property
    def probability_bands(self) -> List[Dict[str, Any]]:
        return [dict(band) for band in self.bands]

    def probability_admission(self, probability: Any) -> Tuple[str, str]:
        return probability_admission(probability, self.bands)

    def evaluate_row(
        self,
        row: Mapping[str, Any],
        *,
        probability_override: Optional[float] = None,
        probability_source: Optional[str] = None,
        payout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Evaluate an already flattened discovery/ledger row."""
        return self.evaluate(
            {},
            None,
            probability_override=probability_override,
            probability_source=probability_source,
            payout=payout,
            _row_override=row,
        )

    def evaluate(
        self,
        candidate: Mapping[str, Any],
        context_card: Optional[Mapping[str, Any]],
        *,
        probability_override: Optional[float] = None,
        probability_source: Optional[str] = None,
        payout: Optional[float] = None,
        _row_override: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Evaluate one candidate and return a complete explainable decision."""
        row = (
            dict(_row_override)
            if _row_override is not None
            else flatten_candidate(candidate, context_card)
        )
        derived = derive_policy_features(row, self.policy)
        row.update(derived)
        playbook, matched_ids, _ = self._select_playbook(row)
        base_decision: Dict[str, Any] = {
            "schema_version": MATCHER_DECISION_SCHEMA_VERSION,
            "policy": dict(self.policy_meta),
            "candidate": {
                "event_id": row.get("event_id"),
                "reading": row.get("reading"),
                "direction": row.get("direction"),
                "trigger_level": row.get("trigger_level"),
                "asset": row.get("asset"),
                "timestamp": row.get("timestamp"),
            },
            "matched_playbook_ids": matched_ids,
            "playbook_id": None,
            "playbook_name": None,
            "status": None,
            "confidence": None,
            "decision": "no_playbook",
            "passed": False,
            "eligible": False,
            "trade_allowed": False,
            "reason": "no_matching_playbook",
            "vetoes": [],
            "policy_vetoes": [],
            "scorecard": None,
            "probability_estimate": None,
            "probability_source": None,
            "investigate": False,
            "discretionary": derived,
            "setup": {},
            "trigger": {},
            "invalidation": {},
            "risk_expectancy": {},
            "sizing": {
                "conviction": 0.0,
                "band_id": "none",
                "probability_band": "unknown",
                "admission": "deny",
                "band_cap": 1.0,
                "probability_used": 0.0,
                "probability_source": probability_source,
                "components": {},
                "weights": dict(self.policy.payload.get("conviction_weights") or {}),
                "axis_weights": dict(self.policy.payload.get("sizing_axis_weights") or {}),
            },
        }
        if playbook is None:
            return base_decision

        playbook_id = str(playbook.get("id"))
        score = score_candidate_v2(
            row, playbook, self.bundle.scorecard, self.profile_calibration or None
        )
        rubric_raw = score.get("probability")
        rubric_probability: Optional[float] = (
            None if rubric_raw is None else float(rubric_raw)
        )
        override_probability = _num(probability_override)
        if override_probability is not None:
            used_probability: Optional[float] = max(
                0.0, min(1.0, float(override_probability))
            )
            source = probability_source or "override"
        else:
            used_probability = rubric_probability
            source = (
                probability_source
                or str(score.get("probability_source") or "unavailable")
            )
        score_probability_source = str(score.get("probability_source") or "unavailable")

        disagreement_threshold = float(
            self.policy.payload.get("model_manual_disagreement_threshold", 0.15)
        )
        model_prob = (
            override_probability
            if override_probability is not None
            and source == "trained_model"
            else None
        )
        disagreement = bool(
            model_prob is not None
            and rubric_probability is not None
            and abs(float(model_prob) - float(rubric_probability))
            > disagreement_threshold
        )
        disagreement_action = str(
            self.policy.payload.get("model_manual_disagreement_action") or "flag"
        ).lower()
        derived["derived.model_disagreement"] = disagreement
        derived["derived.model_disagreement_flag"] = disagreement
        row["derived.model_disagreement"] = disagreement
        row["derived.model_disagreement_flag"] = disagreement
        row["derived.model_disagreement_action"] = disagreement_action

        global_hits = evaluate_vetoes(row, self.global_vetoes)
        playbook_hits = evaluate_vetoes(row, playbook.get("vetoes") or ())
        policy_hits = evaluate_vetoes(row, self.policy_vetoes)
        if disagreement and disagreement_action == "veto":
            policy_hits.append("model_manual_disagreement")
        all_vetoes = list(
            dict.fromkeys([*global_hits, *playbook_hits, *policy_hits])
        )
        score_passed = not all_vetoes

        status = str(playbook.get("status") or "watch")
        confidence = str(playbook.get("confidence") or "low")
        status_allowed = status in self.allow_statuses and status != "excluded"
        if status == "excluded":
            decision = "excluded"
            reason = "excluded_playbook"
        elif all_vetoes:
            decision = "vetoed"
            reason = "veto:" + ",".join(all_vetoes)
        elif disagreement and disagreement_action == "flag":
            decision = "watch_shadow"
            reason = "investigate_model_manual_disagreement"
        elif not status_allowed:
            decision = "watch_shadow"
            reason = f"status_{status}_not_allowed"
        else:
            decision = "pass"
            reason = "passed"

        total = int(score.get("total_score", 0) or 0)
        total_max = int(score.get("total_max", 15) or 15)
        score_margin = (
            max(0.0, min(1.0, total / total_max)) if total_max > 0 else 0.0
        )
        payout_value = float(payout if payout is not None else self.default_payout)
        breakeven = 1.0 / (1.0 + payout_value) if payout_value > -1.0 else BREAKEVEN
        axis_weights = {
            str(k): float(v)
            for k, v in (self.policy.payload.get("sizing_axis_weights") or {}).items()
        }
        weight_sum = sum(axis_weights.values()) or 1.0
        weighted_axis_score = 0.0
        for axis_id, weight in axis_weights.items():
            axis_data = (score.get("axes") or {}).get(axis_id) or {}
            max_score = max(1, int(axis_data.get("max_score", 1) or 1))
            axis_score = int(axis_data.get("score", 0) or 0)
            weighted_axis_score += (weight / weight_sum) * (axis_score / max_score)
        weighted_axis_score = max(0.0, min(1.0, weighted_axis_score))
        edge_target = float(self.policy.payload.get("probability_edge_target", 0.65))
        edge_denom = max(1e-6, edge_target - breakeven)
        probability_edge = max(
            0.0,
            min(
                1.0,
                ((float(used_probability) if used_probability is not None else 0.0) - breakeven)
                / edge_denom,
            ),
        )
        alignment = float(derived.get("derived.tide_wave_ripple_alignment", 0.0) or 0.0)
        conv_weights = {
            str(k): float(v)
            for k, v in (self.policy.payload.get("conviction_weights") or {}).items()
        }
        conv_sum = sum(conv_weights.values()) or 1.0
        components = {
            "score_margin": round(score_margin, 6),
            "weighted_axis_score": round(weighted_axis_score, 6),
            "probability_edge": round(probability_edge, 6),
            "alignment": round(alignment, 6),
        }
        raw_conviction = sum(
            (weight / conv_sum) * float(components.get(name, 0.0))
            for name, weight in conv_weights.items()
        )
        confidence_weight = 1.0 if status_allowed and not all_vetoes else 0.0
        band, band_cap = self._probability_band(used_probability)
        effective_band_cap = band_cap if confidence_weight > 0 else 1.0
        band_admission = str(band.get("admission") or "").strip().lower()
        if band_admission not in ADMISSION_VALUES:
            band_admission = (
                "deny" if str(band.get("id")) == "below_breakeven" else "allow"
            )
        conviction = max(0.0, min(1.0, raw_conviction * confidence_weight))
        if band_admission == "deny":
            conviction = 0.0
        cutoffs = band_score_cutoffs(
            self.bundle.scorecard,
            playbook,
            self.bands,
            self.profile_calibration or None,
        )
        profile_calibration_meta = self.profile_calibration or {}
        calibration_derivation = profile_calibration_meta.get("derivation") or {}
        calibrated_on = (
            profile_calibration_meta.get("fitted_on_split")
            or calibration_derivation.get("source_split")
        )
        oof_meta = (
            profile_calibration_meta.get("day_blocked_oof")
            or calibration_derivation.get("day_blocked_oof")
            or {}
        )

        result = dict(base_decision)
        result.update(
            {
                "playbook_id": playbook_id,
                "playbook_name": playbook.get("name"),
                "status": status,
                "confidence": confidence,
                "decision": decision,
                "passed": bool(score_passed),
                "eligible": bool(decision == "pass"),
                "trade_allowed": bool(
                    decision == "pass"
                    and self.mode != "shadow"
                ),
                "reason": reason,
                "vetoes": all_vetoes,
                "policy_vetoes": policy_hits,
                "scorecard": {
                    "schema_version": score.get("schema_version"),
                    "scorecard_id": score.get("scorecard_id"),
                    "scorecard_version": score.get("scorecard_version"),
                    "calibration_id": score.get("calibration_id"),
                    "calibration_sha256": score.get("calibration_sha256"),
                    "axes": score.get("axes") or {},
                    "total_score": total,
                    "total_max": total_max,
                    "score_offset": int(score.get("score_offset", 0) or 0),
                    "effective_score": int(score.get("effective_score", total) or 0),
                    "probability": (
                        None
                        if rubric_probability is None
                        else round(rubric_probability, 6)
                    ),
                    "probability_source": score_probability_source,
                    "edge": (
                        None
                        if rubric_probability is None
                        else round(rubric_probability - breakeven, 6)
                    ),
                    "expected_value": (
                        None
                        if rubric_probability is None
                        else round(rubric_probability * (1.0 + payout_value) - 1.0, 6)
                    ),
                    "min_total": None,
                    "failed_axis_minimums": [],
                    "passed": bool(score_passed),
                    "profile_calibrated_on": calibrated_on,
                    "calibration_n": oof_meta.get("n"),
                    "profile_calibration_asset": profile_calibration_meta.get(
                        "fitted_on_asset"
                    ),
                    "band_score_cutoffs": cutoffs,
                },
                "probability_estimate": (
                    None if used_probability is None else round(used_probability, 6)
                ),
                "rubric_probability": (
                    None
                    if rubric_probability is None
                    else round(rubric_probability, 6)
                ),
                "probability_source": source,
                "investigate": bool(disagreement and disagreement_action == "flag"),
                "discretionary": derived,
                "setup": {
                    "playbook_id": playbook_id,
                    "status": status,
                    "confidence": confidence,
                    "auction_state": row.get("auction_state.label"),
                    "location": row.get("location.position_vs_value"),
                    "reading": row.get("reading"),
                    "reading_appropriate": derived.get("derived.reading_appropriate"),
                    "trend_vs_range": derived.get("derived.trend_vs_range"),
                    "always_in": derived.get("derived.always_in"),
                    "countertrend_risk": derived.get("derived.countertrend_risk"),
                    "alignment": derived.get("derived.tide_wave_ripple_alignment"),
                    "required_context": (playbook.get("required_evidence") or {}).get("context"),
                },
                "trigger": {
                    "trigger_level": row.get("trigger_level"),
                    "required_evidence": (playbook.get("required_evidence") or {}).get("trigger"),
                    "trigger_score": ((score.get("axes") or {}).get("trigger") or {}).get("score"),
                    "trigger_raw": ((score.get("axes") or {}).get("trigger") or {}).get("raw"),
                    "path_available": row.get("path.available"),
                    "walk_available": row.get("tick_walk_180s.available"),
                },
                "invalidation": {
                    "text": playbook.get("invalidation"),
                    "clarity": derived.get("derived.invalidation_clarity"),
                    "failed_breakout": row.get("structure.failed_breakout"),
                    "breakout_state": row.get("structure.breakout_state"),
                },
                "risk_expectancy": {
                    "payout": payout_value,
                    "breakeven": round(breakeven, 6),
                    "probability_estimate": (
                        None if used_probability is None else round(used_probability, 6)
                    ),
                    "rubric_probability": (
                        None
                        if rubric_probability is None
                        else round(rubric_probability, 6)
                    ),
                    "probability_used": (
                        None if used_probability is None else round(used_probability, 6)
                    ),
                    "probability_source": source,
                    "edge": (
                        None
                        if used_probability is None
                        else round(used_probability - breakeven, 6)
                    ),
                    "expected_value": (
                        None
                        if used_probability is None
                        else round(used_probability * (1.0 + payout_value) - 1.0, 6)
                    ),
                    "probability_band": band.get("id"),
                    "admission": band_admission,
                    "band_cap": effective_band_cap,
                    "conviction": round(conviction, 6),
                },
                "sizing": {
                    "conviction": round(conviction, 6),
                    "band_id": band.get("id"),
                    "probability_band": band.get("id"),
                    "admission": band_admission,
                    "band_cap": effective_band_cap,
                    "raw_band_cap": band_cap,
                    "probability_used": (
                        None if used_probability is None else round(used_probability, 6)
                    ),
                    "probability_estimate": (
                        None if used_probability is None else round(used_probability, 6)
                    ),
                    "rubric_probability": (
                        None
                        if rubric_probability is None
                        else round(rubric_probability, 6)
                    ),
                    "probability_source": source,
                    "components": components,
                    "weights": {k: round(v / conv_sum, 6) for k, v in conv_weights.items()},
                    "axis_weights": axis_weights,
                    "weighted_axis_score": round(weighted_axis_score, 6),
                    "playbook_confidence_weight": confidence_weight,
                },
            }
        )
        return result


def build_playbook_matcher(
    settings: Any,
    *,
    profile_calibration: Optional[Mapping[str, Any]] = None,
    probability_bands: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Optional[PlaybookMatcher]:
    """Build the matcher if configured and enabled; fails closed on bad inputs."""
    return PlaybookMatcher.from_settings(
        settings,
        profile_calibration=profile_calibration,
        probability_bands=probability_bands,
    )


__all__ = [
    "ADMISSION_VALUES",
    "FALLBACK_PROBABILITY_BANDS",
    "MATCHER_DECISION_SCHEMA_VERSION",
    "MATCHER_POLICY_SCHEMA_VERSION",
    "PLAYBOOK_BUNDLE_SCHEMA_VERSION",
    "MatcherPolicy",
    "PlaybookBundle",
    "PlaybookMatcher",
    "build_playbook_matcher",
    "classify_probability_band",
    "derive_policy_features",
    "flatten_candidate",
    "load_bundle",
    "load_matcher_policy",
    "probability_admission",
    "probability_bands_for_settings",
    "sorted_probability_bands",
]
