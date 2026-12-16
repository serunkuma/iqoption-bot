"""Canonical reason-code taxonomy for manual and automated decisions."""

from __future__ import annotations

from typing import Iterable, List, Sequence

DECISION_REASON_CODES = (
    "accept",
    "accept_high_conviction",
    "location",
    "location_unclear",
    "middle_of_range_no_invalidation",
    "context_mismatch",
    "auction_state_unclear",
    "reading_inappropriate",
    "no_trigger",
    "trigger_weak",
    "trigger_missing",
    "invalidation_unclear",
    "invalidation_missing",
    "against_trend",
    "countertrend_risk",
    "trend_conflict",
    "model_disagreement",
    "model_uncalibrated",
    "model_missing",
    "volatility_unsuitable",
    "volatility_dead",
    "session_closed",
    "news_window",
    "rule_violation",
    "score_below_cutoff",
    "playbook_veto",
    "playbook_below_score",
    "playbook_no_match",
    "playbook_excluded",
    "watch_status",
    "signal_conflict",
    "no_clear_signal",
    "signal_selected",
    "not_selected",
    "open_trade",
    "cooldown",
    "signal_expired",
    "execution_suppressed_signal_only",
    "approval_missing",
    "approval_rejected",
    "manual_take",
    "manual_skip",
    "manual_watch",
    "matcher_error",
    "below_breakeven",
    "probability_unknown",
    "condition_wait",
    "condition_cautious",
    "condition_risk_drawdown",
    "condition_risk_losing_streak",
    "unscored",
)

REASON_CODE_CATEGORIES = {
    "accept": ("accept", "accept_high_conviction", "manual_take", "signal_selected"),
    "location": ("location", "location_unclear", "middle_of_range_no_invalidation"),
    "context": ("context_mismatch", "auction_state_unclear", "reading_inappropriate"),
    "trigger": ("no_trigger", "trigger_weak", "trigger_missing"),
    "invalidation": ("invalidation_unclear", "invalidation_missing"),
    "trend": ("against_trend", "countertrend_risk", "trend_conflict"),
    "model": ("model_disagreement", "model_uncalibrated", "model_missing"),
    "volatility_session": (
        "volatility_unsuitable",
        "volatility_dead",
        "session_closed",
        "news_window",
    ),
    "rules": (
        "rule_violation",
        "score_below_cutoff",
        "playbook_veto",
        "playbook_below_score",
        "playbook_no_match",
        "playbook_excluded",
        "watch_status",
    ),
    "probability_band": ("below_breakeven", "probability_unknown"),
    "condition_risk": (
        "condition_wait",
        "condition_cautious",
        "condition_risk_drawdown",
        "condition_risk_losing_streak",
    ),
    "competition": ("signal_conflict", "no_clear_signal", "not_selected"),
    "execution": (
        "open_trade",
        "cooldown",
        "signal_expired",
        "execution_suppressed_signal_only",
        "approval_missing",
        "approval_rejected",
    ),
    "manual": ("manual_skip", "manual_watch", "manual_take"),
    "other": ("matcher_error", "unscored"),
}

_REASON_CODE_SET = frozenset(DECISION_REASON_CODES)


def normalize_reason_codes(codes: Iterable[str], final: str) -> List[str]:
    cleaned: List[str] = []
    for code in codes:
        text = str(code or "").strip().lower().replace(" ", "_")
        if text and text in _REASON_CODE_SET and text != final and text not in cleaned:
            cleaned.append(text)
    if final and final not in cleaned:
        cleaned.append(final)
    return cleaned


def reason_codes_from_text(reason: str, decision: str = "", vetoes: Sequence[str] = ()) -> List[str]:
    """Map trigger/playbook text into canonical reason codes."""
    text = str(reason or "").lower()
    codes: List[str] = []
    if "signal_conflict" in text:
        codes.append("signal_conflict")
    if "no_clear_signal" in text:
        codes.append("no_clear_signal")
    if "cooldown" in text:
        codes.append("cooldown")
    if "open_trade" in text:
        codes.append("open_trade")
    if "expired" in text:
        codes.append("signal_expired")
    if "playbook_" in text or "context_card" in text:
        codes.append("rule_violation")
        if "below_score" in text or "below_threshold" in text:
            codes.append("playbook_below_score")
        elif "no_playbook" in text or "no_matching_playbook" in text or "no match" in text:
            codes.append("playbook_no_match")
        elif "excluded" in text:
            codes.append("playbook_excluded")
        elif "watch" in text:
            codes.append("watch_status")
        else:
            codes.append("playbook_veto")
    if "below_breakeven" in text:
        codes.append("below_breakeven")
    if "probability_unknown" in text:
        codes.append("probability_unknown")
    if "condition_policy_wait" in text or "condition_wait" in text:
        codes.append("condition_wait")
    if "condition_cautious" in text:
        codes.append("condition_cautious")
    if "condition_risk_drawdown" in text:
        codes.append("condition_risk_drawdown")
    if "condition_risk_losing_streak" in text:
        codes.append("condition_risk_losing_streak")
    if (
        "below_threshold" in text
        or "below_score" in text
        or ("below" in text and "below_breakeven" not in text)
    ):
        codes.append("score_below_cutoff")
    if "shadow_probation" in text or "watch" in text:
        codes.append("watch_status")
    if "reentry" in text:
        codes.append("rule_violation")
    if "news" in text:
        codes.append("news_window")
    if "session" in text and "closed" in text:
        codes.append("session_closed")
    if "volatility" in text and "dead" in text:
        codes.append("volatility_dead")
    if "against_trend" in text:
        codes.append("against_trend")
    if "model_disagreement" in text:
        codes.append("model_disagreement")
    for veto in vetoes or ():
        veto_text = str(veto or "").lower()
        if "auction_state_unclear" in veto_text or "unclear" in veto_text:
            codes.append("auction_state_unclear")
        if "volatility_dead" in veto_text:
            codes.append("volatility_dead")
        if "session_closed" in veto_text or "pre_close" in veto_text:
            codes.append("session_closed")
        if "missing_180s" in veto_text:
            codes.append("invalidation_missing")
        if "continuation_after_failed_breakout" in veto_text or "failed_breakout" in veto_text:
            codes.append("context_mismatch")
        if "rotation_against_strong" in veto_text:
            codes.append("against_trend")
        if "middle_of_range" in veto_text:
            codes.append("middle_of_range_no_invalidation")
        if "news_window" in veto_text:
            codes.append("news_window")
        if "model_manual_disagreement" in veto_text or "model_disagreement" in veto_text:
            codes.append("model_disagreement")
        if "trend_regime" in veto_text:
            codes.append("context_mismatch")
    if not codes:
        if decision == "pass" or decision == "take":
            codes.append("accept")
        elif decision == "watch_shadow":
            codes.append("watch_status")
        elif decision in ("vetoed", "skip", "reject"):
            codes.append("manual_skip" if decision == "skip" else "rule_violation")
        else:
            codes.append("unscored")
    if decision == "take" and "accept" not in codes and "manual_take" not in codes:
        codes.insert(0, "accept")
    return list(dict.fromkeys(codes))


__all__ = [
    "DECISION_REASON_CODES",
    "REASON_CODE_CATEGORIES",
    "normalize_reason_codes",
    "reason_codes_from_text",
]
