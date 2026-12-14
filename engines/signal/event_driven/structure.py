"""Structure label: combine the macro auction and the seven-candle picture.

The macro layer says what the last hour did. The seven-candle layer says what
the current auction looks like. This module combines them into one label the
reading gate can use.

The label is deliberately rule based: a state, a directional bias and a
confidence, plus the reasons. The reasons are what make a failed validation
informative instead of another tuning loop.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional, Sequence, Tuple

from engines.data.candles import CandleSnapshot
from engines.data.macro_memory import MacroSnapshot
from engines.data.shared_features import SharedCandleContext, slope

STRUCTURE_STATES = frozenset(
    {"trend_up", "trend_down", "balance", "failed_up", "failed_down", "unclear"}
)

STATE_BIAS = {
    "trend_up": 1,
    "trend_down": -1,
    "failed_up": -1,
    "failed_down": 1,
    "balance": 0,
    "unclear": 0,
}

TREND_OVERLAP_MAX = 0.35
BALANCE_OVERLAP_MIN = 0.60
BALANCE_MIGRATION_MAX = 0.50
TREND_SLOPE_MIN = 0.0


@dataclass(frozen=True)
class StructureLabel:
    """The combined structure state for one decision minute."""

    state: str
    bias: int
    confidence: float
    macro_state: str
    macro_bias: int
    big_picture_state: str
    big_picture_bias: int
    macro_confidence: float = 0.0
    big_picture_confidence: float = 0.0
    reasons: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.state not in STRUCTURE_STATES:
            raise ValueError(f"Unknown structure state: {self.state}")
        if self.macro_state not in STRUCTURE_STATES:
            raise ValueError(f"Unknown macro state: {self.macro_state}")
        if self.big_picture_state not in STRUCTURE_STATES:
            raise ValueError(
                f"Unknown big-picture state: {self.big_picture_state}"
            )
        for value in (self.bias, self.macro_bias, self.big_picture_bias):
            if value not in (-1, 0, 1):
                raise ValueError("Structure bias must be -1, 0, or 1")
        if not 0.0 <= float(self.confidence) <= 1.0:
            raise ValueError("Structure confidence must be in [0, 1]")


def state_bias(state: str) -> int:
    return STATE_BIAS.get(state, 0)


def label_structure(
    macro: MacroSnapshot,
    context: SharedCandleContext,
    candles: Sequence[CandleSnapshot],
) -> StructureLabel:
    """Combine macro and seven-candle structure into one label."""

    if len(candles) < 8:
        raise ValueError("Structure labelling needs eight completed candles")
    big_state, big_bias, big_confidence, big_reasons = _big_picture(context, candles)
    macro_state = macro.state
    macro_bias = macro.bias

    state, bias, confidence, reasons = _combine(
        macro_state,
        macro_bias,
        float(macro.confidence),
        list(macro.reasons),
        big_state,
        big_bias,
        big_confidence,
        big_reasons,
    )
    return StructureLabel(
        state=state,
        bias=bias,
        confidence=confidence,
        macro_state=macro_state,
        macro_bias=macro_bias,
        big_picture_state=big_state,
        big_picture_bias=big_bias,
        macro_confidence=float(macro.confidence),
        big_picture_confidence=big_confidence,
        reasons=tuple(reasons),
    )


def _big_picture(
    context: SharedCandleContext,
    candles: Sequence[CandleSnapshot],
) -> Tuple[str, int, float, list[str]]:
    atr = float(context.atr_7)
    if atr <= 0:
        return "unclear", 0, 0.0, ["atr_not_positive"]

    closes7 = [float(candle.close) for candle in candles[-7:]]
    closes3 = [float(candle.close) for candle in candles[-3:]]
    slope7 = slope(closes7) / atr
    slope3 = slope(closes3) / atr

    features = context.close_features
    overlap = features.get("va_overlap_3v7")
    migration = features.get("poc_migration_3v7")
    consecutive = features.get("consecutive_dir_count")
    consecutive_value = float(consecutive) if consecutive is not None else 0.0
    migration_value = float(migration) if migration is not None else 0.0

    vah7 = context.levels.get("vah_7", context.levels.get("high_7"))
    val7 = context.levels.get("val_7", context.levels.get("low_7"))
    failed_up = False
    failed_down = False
    if vah7 is not None and val7 is not None:
        failed_up = any(
            candle.high > vah7 + 0.25 * atr
            and candle.close <= vah7
            and candle.close < candle.open
            for candle in candles[-2:]
        )
        failed_down = any(
            candle.low < val7 - 0.25 * atr
            and candle.close >= val7
            and candle.close > candle.open
            for candle in candles[-2:]
        )

    reasons = [
        f"slope_7_atr={slope7:.3f}",
        f"slope_3_atr={slope3:.3f}",
        f"va_overlap_3v7={_fmt(overlap)}",
        f"poc_migration_3v7={_fmt(migration)}",
        f"consecutive_dir_count={consecutive_value:.1f}",
    ]

    if failed_up:
        reasons.append("candle_rejected_above_vah_7")
        return "failed_up", -1, 0.6, reasons
    if failed_down:
        reasons.append("candle_rejected_below_val_7")
        return "failed_down", 1, 0.6, reasons

    if overlap is not None:
        overlap_value = float(overlap)
        if (
            overlap_value <= TREND_OVERLAP_MAX
            and slope7 > TREND_SLOPE_MIN
            and (slope3 > 0 or migration_value > 0)
            and consecutive_value > 0
        ):
            reasons.append("separated_value_areas_up")
            confidence = min(1.0, abs(slope7) / 0.5) * (1.0 - overlap_value)
            return "trend_up", 1, min(1.0, confidence), reasons
        if (
            overlap_value <= TREND_OVERLAP_MAX
            and slope7 < -TREND_SLOPE_MIN
            and (slope3 < 0 or migration_value < 0)
            and consecutive_value < 0
        ):
            reasons.append("separated_value_areas_down")
            confidence = min(1.0, abs(slope7) / 0.5) * (1.0 - overlap_value)
            return "trend_down", -1, min(1.0, confidence), reasons
        if (
            overlap_value >= BALANCE_OVERLAP_MIN
            and abs(migration_value) <= BALANCE_MIGRATION_MAX
            and abs(slope7) < 0.25
        ):
            reasons.append("overlapping_value_areas")
            return "balance", 0, min(1.0, overlap_value), reasons

    reasons.append("no_clear_big_picture_state")
    return "unclear", 0, 0.0, reasons


def _combine(
    macro_state: str,
    macro_bias: int,
    macro_confidence: float,
    macro_reasons: list[str],
    big_state: str,
    big_bias: int,
    big_confidence: float,
    big_reasons: list[str],
) -> Tuple[str, int, float, list[str]]:
    reasons = list(macro_reasons) + list(big_reasons)

    if macro_state == big_state and macro_state != "unclear":
        return macro_state, STATE_BIAS[macro_state], max(macro_confidence, big_confidence), reasons
    if macro_state == "unclear" and big_state == "unclear":
        return "unclear", 0, 0.0, reasons + ["both_layers_unclear"]
    if macro_state == "unclear":
        return big_state, big_bias, big_confidence * 0.7, reasons + ["macro_unclear"]
    if big_state == "unclear":
        return macro_state, macro_bias, macro_confidence * 0.7, reasons + ["big_picture_unclear"]
    if macro_state.startswith("failed"):
        return macro_state, macro_bias, macro_confidence * 0.8, reasons + ["macro_failed_overrides"]
    if big_state.startswith("failed"):
        return big_state, big_bias, big_confidence * 0.8, reasons + ["big_picture_failed_overrides"]
    if macro_state.startswith("trend") and big_state == "balance":
        return macro_state, macro_bias, macro_confidence * 0.7, reasons + ["macro_trend_over_balance"]
    if macro_state == "balance" and big_state.startswith("trend"):
        return big_state, big_bias, big_confidence * 0.7, reasons + ["big_picture_trend_over_balance"]
    return "unclear", 0, 0.0, reasons + ["structure_conflict"]


def _fmt(value: Optional[float]) -> str:
    if value is None:
        return "None"
    return f"{float(value):.3f}"


__all__ = [
    "BALANCE_MIGRATION_MAX",
    "BALANCE_OVERLAP_MIN",
    "STATE_BIAS",
    "STRUCTURE_STATES",
    "StructureLabel",
    "TREND_OVERLAP_MAX",
    "label_structure",
    "state_bias",
]
