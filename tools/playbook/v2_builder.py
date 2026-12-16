"""Build and validate the neutral v2 playbook / scorecard / 8-band bundle.

The shared v2 bundle is asset-neutral:
- scorecard: deterministic integer point rules only (no probability table);
- playbook: ten family rules (no asset-fitted score offsets or evidence);
- bands: canonical 8-band vocabulary with the break-even-anchored global fallback.

Asset-specific calibration (probabilities_by_total and family_offsets) belongs
in a pinned manual profile under ``config/manual/{asset}/``.
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any, Dict, Mapping, Sequence

from engines.signal.event_driven.scorecard_v2 import (
    BANDS_V2_SCHEMA_VERSION,
    CANONICAL_BAND_IDS,
    CANONICAL_BAND_SPECS,
    SCORECARD_V2_SCHEMA_VERSION,
    validate_v2_band_table,
)
from tools.playbook.templates import (
    ASSETS,
    GLOBAL_VETOES,
    date_ranges,
    playbook_templates,
)

ROOT = Path(__file__).resolve().parents[2]
BUNDLE_ROOT = ROOT / "config" / "playbooks" / "v2"
POLICY_PATH = ROOT / "config" / "playbooks" / "matcher-policy.json"
REPORT_ROOT = ROOT / "data" / "analysis" / "manual" / "XAUUSD_op"

PLAYBOOK_ID = "iq-event-playbook-v2"
SCORECARD_ID = "iq-manual-scorecard"
SCORECARD_VERSION = "v2"
BANDS_ID = "iq-probability-bands"
BANDS_VERSION = "v2"
SCORECARD_SCHEMA_VERSION = SCORECARD_V2_SCHEMA_VERSION
POLICY_SCHEMA_VERSION = "2.0.0"
POLICY_VERSION = "2"
PAYOUT = 0.86
BREAKEVEN = 1.0 / (1.0 + PAYOUT)
GLOBAL_ACTION_FLOORS = (0.537634, 0.555, 0.570, 0.585, 0.600, 0.620, 0.650)
NEUTRAL_CALIBRATION_SOURCE = "neutral_shared_bundle"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _round(value: float, digits: int = 6) -> float:
    return round(float(value), digits)


def _axis(
    axis_id: str,
    name: str,
    max_score: int,
    question: str,
    components: Sequence[Mapping[str, Any]],
) -> Dict[str, Any]:
    return {
        "id": axis_id,
        "name": name,
        "max_score": int(max_score),
        "question": question,
        "components": [dict(component) for component in components],
    }


def scorecard_axes() -> List[Dict[str, Any]]:
    """Explicit deterministic point rules for the shared v2 scorecard.

    Every component is binary (points or 0) and reads a causal context-card
    field. Missing fields simply do not match; nothing is imputed.
    """
    return [
        _axis(
            "location",
            "Location",
            3,
            "Is the candidate at a meaningful reference with distance from value?",
            [
                {
                    "id": "outside_value",
                    "points": 1,
                    "when": {
                        "field": "location.outside_value_atr",
                        "op": "abs_gte",
                        "value": 0.10,
                    },
                },
                {
                    "id": "range_extreme",
                    "points": 1,
                    "when": {
                        "any": [
                            {
                                "field": "location.range_pos_8",
                                "op": "lte",
                                "value": 0.25,
                            },
                            {
                                "field": "location.range_pos_8",
                                "op": "gte",
                                "value": 0.75,
                            },
                        ]
                    },
                },
                {
                    "id": "distance_from_poc",
                    "points": 1,
                    "when": {
                        "field": "location.distances_atr.dist_poc_3_atr",
                        "op": "abs_gte",
                        "value": 0.50,
                    },
                },
            ],
        ),
        _axis(
            "context",
            "Context",
            3,
            "Does the auction state support this reading?",
            [
                {
                    "id": "auction_primary_support",
                    "points": 1,
                    "when": {
                        "any": [
                            {
                                "all": [
                                    {
                                        "field": "reading",
                                        "op": "eq",
                                        "value": "continuation",
                                    },
                                    {
                                        "field": "auction_state.label",
                                        "op": "in",
                                        "value": ["trend", "acceptance"],
                                    },
                                ]
                            },
                            {
                                "all": [
                                    {
                                        "field": "reading",
                                        "op": "eq",
                                        "value": "rotation",
                                    },
                                    {
                                        "field": "auction_state.label",
                                        "op": "in",
                                        "value": ["balance", "rejection"],
                                    },
                                ]
                            },
                        ]
                    },
                },
                {
                    "id": "auction_probe_support",
                    "points": 1,
                    "when": {
                        "field": "auction_state.label",
                        "op": "eq",
                        "value": "probe",
                    },
                },
                {
                    "id": "value_area_overlap",
                    "points": 1,
                    "when": {
                        "any": [
                            {
                                "field": "auction_state.evidence.va_overlap_3v7",
                                "op": "gte",
                                "value": 0.55,
                            },
                            {
                                "field": "structure.va_overlap_3v7",
                                "op": "gte",
                                "value": 0.55,
                            },
                        ]
                    },
                },
            ],
        ),
        _axis(
            "trigger",
            "Trigger",
            3,
            "Is there explicit acceptance, outside-time, or favorable impulse evidence?",
            [
                {
                    "id": "acceptance_time",
                    "points": 1,
                    "when": {
                        "field": "auction_state.evidence.acceptance_time_ratio",
                        "op": "gte",
                        "value": 0.50,
                    },
                },
                {
                    "id": "time_outside_value",
                    "points": 1,
                    "when": {
                        "field": "auction_state.evidence.time_outside_value_8",
                        "op": "gte",
                        "value": 0.50,
                    },
                },
                {
                    "id": "favorable_impulse",
                    "points": 1,
                    "when": {
                        "any": [
                            {
                                "all": [
                                    {
                                        "field": "direction",
                                        "op": "eq",
                                        "value": "CALL",
                                    },
                                    {
                                        "field": "tick_walk_180s.final_30s_impulse_atr3",
                                        "op": "gte",
                                        "value": 0.25,
                                    },
                                ]
                            },
                            {
                                "all": [
                                    {
                                        "field": "direction",
                                        "op": "eq",
                                        "value": "PUT",
                                    },
                                    {
                                        "field": "tick_walk_180s.final_30s_impulse_atr3",
                                        "op": "lte",
                                        "value": -0.25,
                                    },
                                ]
                            },
                        ]
                    },
                },
            ],
        ),
        _axis(
            "structure",
            "Structure",
            2,
            "Is the short-term structure aligned or has a breakout failed?",
            [
                {
                    "id": "clear_short_term",
                    "points": 1,
                    "when": {
                        "field": "structure.short_term",
                        "op": "in",
                        "value": ["HH/HL", "LH/LL"],
                    },
                },
                {
                    "id": "breakout_or_failed_breakout",
                    "points": 1,
                    "when": {
                        "any": [
                            {
                                "field": "structure.breakout_state",
                                "op": "in",
                                "value": [
                                    "breaking_up",
                                    "breaking_down",
                                    "failed_up",
                                    "failed_down",
                                ],
                            },
                            {
                                "field": "structure.failed_breakout",
                                "op": "is_true",
                            },
                        ]
                    },
                },
            ],
        ),
        _axis(
            "volatility_session",
            "Volatility / session",
            2,
            "Is volatility suitable and the session phase tradable?",
            [
                {
                    "id": "tradable_volatility",
                    "points": 1,
                    "when": {
                        "field": "volatility.state",
                        "op": "in",
                        "value": ["active", "expanding", "stable"],
                    },
                },
                {
                    "id": "tradable_session",
                    "points": 1,
                    "when": {
                        "field": "session.phase",
                        "op": "in",
                        "value": ["first_hour", "midday", "open", "close"],
                    },
                },
            ],
        ),
        _axis(
            "path_180s",
            "Path / 180s walk",
            2,
            "Does the 180s pre-trigger walk support the candidate side?",
            [
                {
                    "id": "walk_side_relation",
                    "points": 1,
                    "when": {
                        "any": [
                            {
                                "all": [
                                    {
                                        "field": "reading",
                                        "op": "eq",
                                        "value": "continuation",
                                    },
                                    {
                                        "field": "tick_walk_180s.aligned_with_side",
                                        "op": "is_true",
                                    },
                                ]
                            },
                            {
                                "all": [
                                    {
                                        "field": "reading",
                                        "op": "eq",
                                        "value": "rotation",
                                    },
                                    {
                                        "field": "tick_walk_180s.against_side",
                                        "op": "is_true",
                                    },
                                ]
                            },
                        ]
                    },
                },
                {
                    "id": "walk_persistence",
                    "points": 1,
                    "when": {
                        "field": "tick_walk_180s.trend_persistence",
                        "op": "gte",
                        "value": 0.50,
                    },
                },
            ],
        ),
    ]


def _neutral_scorecard() -> Dict[str, Any]:
    axes = scorecard_axes()
    return {
        "schema_version": SCORECARD_SCHEMA_VERSION,
        "scorecard_id": SCORECARD_ID,
        "scorecard_version": SCORECARD_VERSION,
        "playbook_id": PLAYBOOK_ID,
        "playbook_version": "v2",
        "payout_rate": PAYOUT,
        "breakeven": _round(BREAKEVEN),
        "total_max_score": sum(int(axis["max_score"]) for axis in axes),
        "axes": axes,
    }


def _neutral_bands() -> Dict[str, Any]:
    bands = []
    for index, (band_id, admission, cap) in enumerate(CANONICAL_BAND_SPECS):
        minimum = 0.0 if index == 0 else float(GLOBAL_ACTION_FLOORS[index - 1])
        bands.append(
            {
                "id": band_id,
                "min_probability": minimum,
                "admission": admission,
                "cap": float(cap),
            }
        )
    normalized = validate_v2_band_table(bands)
    return {
        "schema_version": BANDS_V2_SCHEMA_VERSION,
        "bands_id": BANDS_ID,
        "version": BANDS_VERSION,
        "canonical_ids": list(CANONICAL_BAND_IDS),
        "bands": normalized,
        "derivation": {
            "basis": "breakeven_anchored_neutral_global_fallback",
            "payout_rate": PAYOUT,
            "breakeven": _round(BREAKEVEN),
            "thresholds": [0.0, *GLOBAL_ACTION_FLOORS],
            "canonical_caps": {
                band_id: float(cap)
                for band_id, _admission, cap in CANONICAL_BAND_SPECS
            },
            "canonical_admissions": {
                band_id: admission
                for band_id, admission, _cap in CANONICAL_BAND_SPECS
            },
            "note": (
                "Neutral conservative fallback. Manual profiles pin their own "
                "asset-specific calibration and canonical 8-band table; profile "
                "action floors must stay at or above break-even."
            ),
        },
    }


def _neutral_playbooks(created_at: str) -> Dict[str, Any]:
    templates = sorted(
        playbook_templates(),
        key=lambda item: (
            int(item.get("priority", 999) or 999),
            str(item.get("id") or ""),
        ),
    )
    playbooks_out: list[Dict[str, Any]] = []
    for template in templates:
        playbook_id = str(template["id"])
        playbooks_out.append(
            {
                "id": playbook_id,
                "name": template.get("name"),
                "description": template.get("description"),
                "priority": int(template.get("priority", 999) or 999),
                "status": "production",
                "confidence": "low",
                "status_basis": "owner_hard_cut_production",
                "dna": dict(template.get("dna") or {}),
                "match": dict(template.get("match") or {}),
                "vetoes": [dict(v) for v in (template.get("vetoes") or ())],
                "required_evidence": dict(template.get("required_evidence") or {}),
                "invalidation": template.get("invalidation"),
                "scorecard_ref": {
                    "scorecard_id": SCORECARD_ID,
                    "scorecard_version": SCORECARD_VERSION,
                    "profile": playbook_id,
                },
            }
        )
    return {
        "schema_version": "2.0.0",
        "playbook_id": PLAYBOOK_ID,
        "version": "v2",
        "status": "production",
        "created_at": created_at,
        "frozen_at": created_at,
        "payout_rate": PAYOUT,
        "breakeven": _round(BREAKEVEN),
        "context_card_schema_version": "1.1.0",
        "policy_version": POLICY_VERSION,
        "asset_scope": list(ASSETS),
        "neutral": True,
        "family_offset_policy": "profile_calibration_only",
        "scorecard_ref": {
            "scorecard_id": SCORECARD_ID,
            "scorecard_version": SCORECARD_VERSION,
        },
        "bands_ref": {"bands_id": BANDS_ID, "bands_version": BANDS_VERSION},
        "global_vetoes": GLOBAL_VETOES,
        "playbooks": playbooks_out,
        "excluded": [],
        "provenance": {
            "calibration_source": NEUTRAL_CALIBRATION_SOURCE,
            "evaluation_splits": date_ranges(),
        },
    }


def _worked_example() -> Dict[str, Any]:
    row = {
        "event_id": 4,
        "reading": "rotation",
        "direction": "PUT",
        "trigger_level": "high_3",
        "auction_state.label": "probe",
        "location.outside_value_atr": 0.4,
        "location.range_pos_8": 0.9,
        "location.distances_atr.dist_poc_3_atr": 0.8,
        "auction_state.evidence.va_overlap_3v7": 0.3,
        "volatility.state": "active",
        "session.phase": "midday",
        "tick_walk_180s.available": True,
        "tick_walk_180s.trend_persistence": 0.6,
        "structure.breakout_state": "none",
        "structure.short_breakout": False,
    }
    return {
        "description": (
            "Neutral v2 calculation: sum deterministic axis points, add the "
            "profile-local family offset and look up the profile-local "
            "probabilities_by_total table. This shared example has no asset "
            "calibration; a pinned profile supplies both."
        ),
        "input_fields": row,
        "scorecard_id": SCORECARD_ID,
        "scorecard_version": SCORECARD_VERSION,
        "note": "Profile calibration is supplied by the pinned manual profile.",
    }


def build_v2_bundle(
    parquet_path: Path | None = None,
    *,
    write: bool = True,
    update_policy: bool = True,
    force: bool = False,
) -> Dict[str, Any]:
    """Build/validate the neutral v2 bundle without reading asset data."""
    del parquet_path  # neutral builder never reads an asset parquet
    created_at = _now_iso()
    scorecard = _neutral_scorecard()
    playbook_payload = _neutral_playbooks(created_at)
    bands_payload = _neutral_bands()
    bands_sha = hashlib.sha256(
        json.dumps(bands_payload, sort_keys=True, indent=2).encode("utf-8")
    ).hexdigest()
    report: Dict[str, Any] = {
        "created_at": created_at,
        "payout": PAYOUT,
        "breakeven": _round(BREAKEVEN),
        "neutral": True,
        "scorecard": scorecard,
        "playbook": playbook_payload,
        "bands": bands_payload,
    }
    bundle_paths: Dict[str, Path] = {}
    if write:
        if BUNDLE_ROOT.exists() and not force:
            raise ValueError(
                f"refusing to overwrite frozen v2 bundle: {BUNDLE_ROOT}; pass --force"
            )
        if BUNDLE_ROOT.exists() and force:
            import shutil

            shutil.rmtree(BUNDLE_ROOT)
        BUNDLE_ROOT.mkdir(parents=True, exist_ok=True)
        bundle_paths = {
            "playbook": BUNDLE_ROOT / "playbook.json",
            "scorecard": BUNDLE_ROOT / "scorecard.json",
            "bands": BUNDLE_ROOT / "bands.json",
            "manifest": BUNDLE_ROOT / "manifest.json",
        }
        _write_json(bundle_paths["bands"], bands_payload)
        bands_sha = _sha256(bundle_paths["bands"])
        scorecard["band_reference"] = {
            "bands_id": BANDS_ID,
            "bands_version": BANDS_VERSION,
            "bands_sha256": bands_sha,
        }
        _write_json(bundle_paths["scorecard"], scorecard)
        _write_json(bundle_paths["playbook"], playbook_payload)
        playbook_sha = _sha256(bundle_paths["playbook"])
        scorecard_sha = _sha256(bundle_paths["scorecard"])
        manifest = {
            "schema_version": "2.0.0",
            "tool_version": "2.0.0",
            "version": "v2",
            "playbook_id": PLAYBOOK_ID,
            "status": "production",
            "created_at": created_at,
            "frozen_at": created_at,
            "neutral": True,
            "playbook_sha256": playbook_sha,
            "scorecard_sha256": scorecard_sha,
            "bands_sha256": bands_sha,
            "scorecard_schema_version": SCORECARD_SCHEMA_VERSION,
            "bands_schema_version": BANDS_V2_SCHEMA_VERSION,
            "bands_id": BANDS_ID,
            "bands_version": BANDS_VERSION,
            "calibration_source": NEUTRAL_CALIBRATION_SOURCE,
            "calibration_owner": "pinned_manual_profile",
            "family_offset_owner": "pinned_manual_profile",
            "payout_rate": PAYOUT,
            "breakeven": _round(BREAKEVEN),
            "context_card_schema_version": "1.1.0",
            "allow_statuses": ["production"],
            "playbooks": [
                {"id": pb["id"], "status": pb["status"]}
                for pb in playbook_payload["playbooks"]
            ],
            "status_counts": {"production": len(playbook_payload["playbooks"])},
        }
        _write_json(bundle_paths["manifest"], manifest)
        example_path = BUNDLE_ROOT / "examples" / "worked_example.json"
        _write_json(example_path, _worked_example())
        bundle_paths["worked_example"] = example_path
        if update_policy and POLICY_PATH.is_file():
            policy = json.loads(POLICY_PATH.read_text(encoding="utf-8"))
            policy["schema_version"] = POLICY_SCHEMA_VERSION
            policy["policy_version"] = POLICY_VERSION
            policy["description"] = (
                "Matcher-policy overlay for v2: derived discretionary features, "
                "extra vetoes, conviction weights, and the canonical 8-band "
                "break-even-anchored global fallback. Asset calibration lives in "
                "pinned profiles, never in this policy or the shared bundle."
            )
            policy["probability_bands"] = bands_payload["bands"]
            policy["bands_ref"] = {
                "bands_id": BANDS_ID,
                "bands_version": BANDS_VERSION,
                "bands_sha256": bands_sha,
            }
            sizing_weights = dict(policy.get("sizing_axis_weights") or {})
            sizing_weights.pop("risk_expectancy", None)
            if sizing_weights:
                policy["sizing_axis_weights"] = sizing_weights
            _write_json(POLICY_PATH, policy)
        REPORT_ROOT.mkdir(parents=True, exist_ok=True)
        (REPORT_ROOT / "playbook_v2_report.json").write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        (REPORT_ROOT / "playbook_v2_report.md").write_text(
            render_v2_report(report), encoding="utf-8"
        )
        report["bundle_paths"] = {
            key: str(value) for key, value in bundle_paths.items()
        }
    return report


def render_v2_report(report: Mapping[str, Any]) -> str:
    scorecard = report["scorecard"]
    bands = report["bands"]["bands"]
    lines = [
        "# Playbook v2 neutral build report",
        "",
        f"Payout {report['payout']}, break-even {report['breakeven']}.",
        "Shared bundle is asset-neutral; profile calibration blocks own "
        "asset-specific probabilities and family offsets.",
        "",
        "## Scorecard axes",
        "",
        "| Axis | Max | Components |",
        "|---|---:|---|",
    ]
    for axis in scorecard["axes"]:
        lines.append(
            f"| {axis['id']} | {axis['max_score']} | "
            f"{', '.join(c['id'] for c in axis['components'])} |"
        )
    lines.extend(
        [
            "",
            "## Global 8-band fallback",
            "",
            "| Band | Min probability | Admission | Cap |",
            "|---|---:|---|---:|",
        ]
    )
    for band in bands:
        lines.append(
            f"| {band['id']} | {band['min_probability']} | "
            f"{band['admission']} | {band['cap']} |"
        )
    lines.extend(
        [
            "",
            "No asset-fitted probability table, score offsets, or evidence are "
            "stored in the shared bundle.",
        ]
    )
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    print(json.dumps(build_v2_bundle(write=False), indent=2, sort_keys=True))
