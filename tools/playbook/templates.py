"""Playbook v1 family templates, corpus splits, and promotion gates."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from engines.signal.event_driven.playbook import BREAKEVEN, DEFAULT_PAYOUT

PLAYBOOK_ID = "iq-event-playbook"
PLAYBOOK_VERSION_DEFAULT = "v1"
TOOL_VERSION = "1.0.0"

ASSETS: Tuple[str, ...] = (
    "US2000_N",
    "XAUUSD_op",
    "USSPX500_N",
    "USOUSD_op",
    "DXY",
)

ASSET_HISTORY_FOLDER: Dict[str, str] = {
    "US2000_N": "US2000_N",
    "XAUUSD_op": "XAUUSD-op",
    "USSPX500_N": "USSPX500_N",
    "USOUSD_op": "USOUSD-op",
    "DXY": "DXY",
}

# Date splits use UTC calendar days of the tick timestamp.
DISCOVERY_DATES: Dict[str, Tuple[str, str]] = {
    "US2000_N": ("2026-12-07", "2026-12-10"),
    "XAUUSD_op": ("2026-12-07", "2026-12-10"),
    "USSPX500_N": ("2026-12-08", "2026-12-11"),
    "USOUSD_op": ("2026-12-08", "2026-12-11"),
    "DXY": ("2026-12-08", "2026-12-11"),
}
HOLDOUT_DATES: Dict[str, Tuple[str, str]] = {
    "US2000_N": ("2026-12-11", "2026-12-11"),
    "XAUUSD_op": ("2026-12-11", "2026-12-11"),
    "USSPX500_N": ("2026-12-14", "2026-12-14"),
    "USOUSD_op": ("2026-12-14", "2026-12-14"),
    "DXY": ("2026-12-14", "2026-12-14"),
}

GATE_CONFIG: Dict[str, Any] = {
    "discovery_min_pooled": 150,
    "discovery_min_assets": 4,
    "discovery_min_per_asset": 15,
    "discovery_min_win_rate": 0.55,
    "discovery_min_wilson_low": 0.50,
    "discovery_require_positive_ev": True,
    "discovery_min_days": 2,
    "max_single_asset_share": 0.40,
    "holdout_min_pooled": 40,
    "holdout_min_win_rate": BREAKEVEN,
    "holdout_require_positive_ev": True,
    "holdout_min_nonnegative_assets": 3,
    "live_min_n_for_veto": 10,
    "watch_min_discovery_pooled": 50,
    "scorecard_min_selected": 10,
    "scorecard_min_coverage": 0.05,
}

GLOBAL_VETOES: List[Dict[str, Any]] = [
    {
        "id": "auction_state_unclear",
        "field": "auction_state.label",
        "op": "eq",
        "value": "unclear",
    },
    {
        "id": "volatility_dead",
        "field": "volatility.state",
        "op": "eq",
        "value": "dead",
    },
    {
        "id": "session_closed_or_pre_close",
        "field": "session.phase",
        "op": "in",
        "value": ["closed", "pre_close"],
    },
    {
        "id": "missing_180s_walk",
        "field": "tick_walk_180s.available",
        "op": "is_false",
    },
    {
        "id": "continuation_after_failed_breakout",
        "when": {
            "all": [
                {"field": "reading", "op": "eq", "value": "continuation"},
                {"field": "structure.failed_breakout", "op": "is_true"},
            ]
        },
    },
    {
        "id": "rotation_against_strong_180s_without_rejection",
        "when": {
            "all": [
                {"field": "reading", "op": "eq", "value": "rotation"},
                {"field": "tick_walk_180s.against_side", "op": "is_true"},
                {"field": "tick_walk_180s.abs_net_move_atr3", "op": "gte", "value": 1.0},
                {
                    "field": "auction_state.label",
                    "op": "not_in",
                    "value": ["rejection", "balance"],
                },
                {"field": "structure.failed_breakout", "op": "is_false"},
            ]
        },
    },
]

ROTATION_VETOES: List[Dict[str, Any]] = [
    {"id": "trend_regime_veto", "field": "auction_state.label", "op": "eq", "value": "trend"},
]
CONTINUATION_VETOES: List[Dict[str, Any]] = [
    {
        "id": "continuation_failed_breakout_veto",
        "field": "structure.failed_breakout",
        "op": "is_true",
    }
]


def _playbook(
    *,
    playbook_id: str,
    name: str,
    event_id: int,
    reading: str,
    priority: int,
    match: Mapping[str, Any],
    vetoes: Sequence[Mapping[str, Any]],
    required_evidence: Mapping[str, Any],
    invalidation: str,
    description: str,
) -> Dict[str, Any]:
    trigger_levels = {
        1: ["vah_3", "val_3"],
        2: ["vah_3", "val_3"],
        3: ["poc_3"],
        4: ["high_3", "low_3"],
        5: ["high_7", "low_7"],
    }[event_id]
    return {
        "id": playbook_id,
        "name": name,
        "status": "watch",
        "confidence": "low",
        "priority": priority,
        "description": description,
        "dna": {
            "event_ids": [event_id],
            "readings": [reading],
            "trigger_levels": trigger_levels,
            "directions": ["CALL", "PUT"],
        },
        "match": dict(match),
        "vetoes": [dict(item) for item in vetoes],
        "required_evidence": dict(required_evidence),
        "invalidation": invalidation,
        "scorecard_ref": {
            "scorecard_id": "iq-manual-scorecard",
            "profile": playbook_id,
        },
        "evidence": {},
        "missed_gates": [],
    }


def playbook_templates() -> List[Dict[str, Any]]:
    """Return the ten candidate-family playbook templates."""
    return [
        _playbook(
            playbook_id="pb-e1-rotation-responsive-fade",
            name="Responsive fade at value edge",
            event_id=1,
            reading="rotation",
            priority=10,
            match={
                "all": [
                    {
                        "field": "auction_state.label",
                        "op": "in",
                        "value": ["balance", "rejection", "probe"],
                    }
                ]
            },
            vetoes=ROTATION_VETOES,
            required_evidence={
                "context": ["edge_probe rotation", "balance or rejection at value edge"],
                "trigger": ["failed probe / rejection ticks", "180s exhaustion or against-move"],
                "invalidation": ["acceptance beyond the tested value edge"],
            },
            invalidation="Acceptance and holding beyond the tested value edge.",
            description="Fade a failed probe at the 3-candle value edge in balance/rejection context.",
        ),
        _playbook(
            playbook_id="pb-e1-continuation-initiative-breakout",
            name="Initiative breakout",
            event_id=1,
            reading="continuation",
            priority=11,
            match={
                "all": [
                    {
                        "field": "auction_state.label",
                        "op": "in",
                        "value": ["trend", "acceptance"],
                    }
                ]
            },
            vetoes=CONTINUATION_VETOES,
            required_evidence={
                "context": ["edge_probe continuation", "trend or acceptance outside value"],
                "trigger": ["follow-through / acceptance time", "180s alignment"],
                "invalidation": ["snap back inside value"],
            },
            invalidation="Price snaps back and accepts inside the prior value area.",
            description="Join an accepted edge breakout in trend/acceptance context.",
        ),
        _playbook(
            playbook_id="pb-e2-rotation-failed-breakout-reversal",
            name="Failed-breakout reversal",
            event_id=2,
            reading="rotation",
            priority=20,
            match={
                "any": [
                    {"field": "structure.failed_breakout", "op": "is_true"},
                    {
                        "field": "auction_state.label",
                        "op": "in",
                        "value": ["rejection", "balance"],
                    },
                ]
            },
            vetoes=ROTATION_VETOES,
            required_evidence={
                "context": ["edge_reentry rotation", "failed breakout / trap risk"],
                "trigger": ["rejection back through the breakout level"],
                "invalidation": ["reclaim/acceptance in breakout direction"],
            },
            invalidation="Reclaim and acceptance in the original breakout direction.",
            description="Trade the failed re-entry of a value edge back toward value.",
        ),
        _playbook(
            playbook_id="pb-e2-continuation-edge-reentry-bounce",
            name="Edge re-entry bounce continuation",
            event_id=2,
            reading="continuation",
            priority=21,
            match={
                "all": [
                    {
                        "field": "auction_state.label",
                        "op": "in",
                        "value": ["trend", "acceptance", "probe"],
                    }
                ]
            },
            vetoes=CONTINUATION_VETOES,
            required_evidence={
                "context": [
                    "edge_reentry continuation",
                    "price returns to edge-reentry, pauses and bounces back",
                ],
                "trigger": ["bounce through the re-tested edge", "180s alignment"],
                "invalidation": ["failure back inside value / failed breakout"],
            },
            invalidation="Price fails back inside value after the edge-reentry test.",
            description="Continue after a re-test of the value edge pauses and bounces back.",
        ),
        _playbook(
            playbook_id="pb-e3-rotation-poc-rotation",
            name="POC rotation",
            event_id=3,
            reading="rotation",
            priority=30,
            match={
                "all": [
                    {
                        "field": "auction_state.label",
                        "op": "in",
                        "value": ["balance", "rejection"],
                    }
                ]
            },
            vetoes=ROTATION_VETOES,
            required_evidence={
                "context": ["centre_touch rotation", "balance / two-sided trade around POC"],
                "trigger": ["rejection at POC", "rotation evidence"],
                "invalidation": ["acceptance through POC with follow-through"],
            },
            invalidation="Acceptance through POC with follow-through.",
            description="Rotate away from POC after a centre touch in balance.",
        ),
        _playbook(
            playbook_id="pb-e3-continuation-centre-break",
            name="Centre break continuation",
            event_id=3,
            reading="continuation",
            priority=31,
            match={
                "all": [
                    {
                        "field": "auction_state.label",
                        "op": "in",
                        "value": ["trend", "acceptance"],
                    }
                ]
            },
            vetoes=CONTINUATION_VETOES,
            required_evidence={
                "context": ["centre_touch continuation", "trend or acceptance"],
                "trigger": ["follow-through through centre", "180s alignment"],
                "invalidation": ["failure back inside value / failed breakout"],
            },
            invalidation="Price fails back through the centre and accepts inside value.",
            description="Continue through the centre touch when trend/acceptance supports it.",
        ),
        _playbook(
            playbook_id="pb-e4-rotation-liquidity-sweep-reversal",
            name="Liquidity sweep reversal",
            event_id=4,
            reading="rotation",
            priority=40,
            match={
                "all": [
                    {
                        "field": "auction_state.label",
                        "op": "in",
                        "value": ["rejection", "balance", "probe"],
                    }
                ]
            },
            vetoes=ROTATION_VETOES,
            required_evidence={
                "context": ["extreme_sweep rotation", "sweep beyond high_3/low_3"],
                "trigger": ["failed hold / reversal ticks", "180s extreme"],
                "invalidation": ["acceptance beyond the swept extreme"],
            },
            invalidation="Acceptance beyond the swept high_3/low_3 extreme.",
            description="Fade a failed sweep beyond the 3-candle extreme.",
        ),
        _playbook(
            playbook_id="pb-e4-continuation-sweep-continuation",
            name="Sweep continuation",
            event_id=4,
            reading="continuation",
            priority=41,
            match={
                "all": [
                    {
                        "field": "auction_state.label",
                        "op": "in",
                        "value": ["trend", "acceptance"],
                    }
                ]
            },
            vetoes=CONTINUATION_VETOES,
            required_evidence={
                "context": ["extreme_sweep continuation", "trend/acceptance"],
                "trigger": ["follow-through after sweep", "180s alignment"],
                "invalidation": ["failure back inside prior range"],
            },
            invalidation="Price fails back inside the prior range after the sweep.",
            description="Continue with a sweep breakout that is accepted.",
        ),
        _playbook(
            playbook_id="pb-e5-rotation-macro-extreme-fade",
            name="Macro extreme fade",
            event_id=5,
            reading="rotation",
            priority=50,
            match={
                "all": [
                    {
                        "field": "auction_state.label",
                        "op": "in",
                        "value": ["balance", "rejection", "probe"],
                    }
                ]
            },
            vetoes=ROTATION_VETOES,
            required_evidence={
                "context": ["macro_extreme_test rotation", "price at high_7/low_7"],
                "trigger": ["rejection at macro extreme"],
                "invalidation": ["acceptance beyond macro extreme"],
            },
            invalidation="Acceptance beyond the macro high_7/low_7 extreme.",
            description="Fade a rejected test of the 7-candle macro extreme.",
        ),
        _playbook(
            playbook_id="pb-e5-continuation-macro-breakout",
            name="Macro breakout continuation",
            event_id=5,
            reading="continuation",
            priority=51,
            match={
                "all": [
                    {
                        "field": "auction_state.label",
                        "op": "in",
                        "value": ["trend", "acceptance"],
                    }
                ]
            },
            vetoes=CONTINUATION_VETOES,
            required_evidence={
                "context": ["macro_extreme_test continuation", "acceptance outside macro range"],
                "trigger": ["follow-through and pullback hold"],
                "invalidation": ["failure back inside range"],
            },
            invalidation="Price fails back inside the macro range.",
            description="Continue after accepted macro extreme breakout.",
        ),
    ]


def split_for(asset: str, provenance: str, day: str) -> Optional[str]:
    if provenance == "live":
        return "live_validation"
    if provenance != "synthetic_5s":
        return None
    discovery = DISCOVERY_DATES.get(asset)
    holdout = HOLDOUT_DATES.get(asset)
    if discovery and discovery[0] <= day <= discovery[1]:
        return "discovery"
    if holdout and holdout[0] <= day <= holdout[1]:
        return "holdout"
    return None


def date_ranges() -> Dict[str, Any]:
    return {
        "discovery": {asset: list(values) for asset, values in DISCOVERY_DATES.items()},
        "holdout": {asset: list(values) for asset, values in HOLDOUT_DATES.items()},
        "live": {asset: "all available live ticks" for asset in ASSETS},
    }


__all__ = [
    "ASSETS",
    "ASSET_HISTORY_FOLDER",
    "CONTINUATION_VETOES",
    "DISCOVERY_DATES",
    "GATE_CONFIG",
    "GLOBAL_VETOES",
    "HOLDOUT_DATES",
    "PLAYBOOK_ID",
    "PLAYBOOK_VERSION_DEFAULT",
    "ROTATION_VETOES",
    "TOOL_VERSION",
    "date_ranges",
    "playbook_templates",
    "split_for",
]
