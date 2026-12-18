"""Append-only decision journal for manual and automated candidate decisions.

The candidate ledger records what the engine evaluated; the decision journal
records what was decided (take/skip/watch, manual score, reason codes, playbook
and model opinions, signal-conflict outcome). Rejected candidates are still
labelled at the 60-second horizon so the journal can feed the v5 learning loop.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, TextIO

from engines.events.reason_codes import normalize_reason_codes, reason_codes_from_text
from engines.storage.lane_layout import lane_work_directory

DECISION_JOURNAL_SCHEMA_VERSION = "1.1.0"
DECISION_LABEL_SECONDS = 60
DEFAULT_DECISION_REASONS = (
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
    "unscored",
)


@dataclass
class _PendingDecision:
    timestamp: float
    entry_price: float
    direction_code: int
    asset: str = ""
    candidate_id: Optional[str] = None
    expiry: int = DECISION_LABEL_SECONDS
    resolved: bool = False
    missing: bool = False


class DecisionJournal:
    """Stream decision rows and resolve their forward 60-second labels."""

    def __init__(
        self,
        *,
        source: str,
        run_id: str,
        root: Path,
        enabled: bool = True,
        max_tick_delay_seconds: float = 2.0,
        assets: Sequence[str] = (),
        lane: Optional[str] = None,
    ) -> None:
        if not source:
            raise ValueError("Decision journal source is required")
        if not run_id:
            raise ValueError("Decision journal run_id is required")
        asset_values = [str(item) for item in assets if str(item or "").strip()]
        if lane is not None:
            lane_value = str(lane).strip()
            if not lane_value:
                raise ValueError("Decision journal lane must be non-empty")
            if asset_values and any(value != lane_value for value in asset_values):
                raise ValueError(
                    "DecisionJournal is single-lane; lane "
                    f"{lane_value!r} conflicts with assets {sorted(set(asset_values))!r}"
                )
        else:
            unique = sorted(set(asset_values))
            if len(unique) != 1:
                raise ValueError(
                    "DecisionJournal requires exactly one lane/asset; "
                    "use one journal per lane"
                )
            lane_value = unique[0]
        self.source = source
        self.run_id = run_id
        self.root = Path(root)
        self.lane = lane_value
        self.enabled = bool(enabled)
        self.max_tick_delay_seconds = float(max_tick_delay_seconds)
        self.directory = lane_work_directory(self.root, source, run_id, self.lane)
        self._sequence = 0
        self._pending: Dict[str, _PendingDecision] = {}
        self._candidate_ids: Dict[str, Optional[str]] = {}
        self._decisions: Optional[TextIO] = None
        self._labels: Optional[TextIO] = None
        if self.enabled:
            self.directory.mkdir(parents=True, exist_ok=True)
            self._decisions = (self.directory / "decisions.jsonl").open(
                "a", encoding="utf-8"
            )
            self._labels = (self.directory / "labels.jsonl").open(
                "a", encoding="utf-8"
            )
            metadata = {
                "decision_journal_schema_version": DECISION_JOURNAL_SCHEMA_VERSION,
                "layout": "per_lane_v1",
                "source": source,
                "run_id": run_id,
                "lane": self.lane,
                "assets": [self.lane],
                "created_at": datetime.now(timezone.utc).isoformat(),
                "reason_codes": list(DEFAULT_DECISION_REASONS),
            }
            (self.directory / "journal.json").write_text(
                json.dumps(metadata, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )

    @property
    def count(self) -> int:
        return self._sequence

    def record(
        self,
        *,
        timestamp: float,
        asset: str,
        entry_price: float,
        event_id: Optional[int] = None,
        reading: Optional[str] = None,
        direction: Optional[str] = None,
        trigger_level: Optional[str] = None,
        candidate_id: Optional[str] = None,
        workflow: str = "auto",
        execution_policy: str = "signal_only",
        engine_mode: str = "manual",
        action: str = "skip",
        reason_codes: Optional[Iterable[str]] = None,
        primary_reason: Optional[str] = None,
        scores: Optional[Mapping[str, Any]] = None,
        probability_band: Optional[str] = None,
        manual_probability: Optional[float] = None,
        playbook: Optional[Mapping[str, Any]] = None,
        model_opinion: Optional[Mapping[str, Any]] = None,
        profile: Optional[Mapping[str, Any]] = None,
        policy: Optional[Mapping[str, Any]] = None,
        decision_source: str = "engine",
        operator_note: str = "",
        process_compliance: Optional[Mapping[str, Any]] = None,
        candidate_rank: Optional[int] = None,
        clear_winner: Optional[bool] = None,
        signal_conflict: Optional[bool] = None,
        condition: Optional[Mapping[str, Any]] = None,
        context_card: Optional[Mapping[str, Any]] = None,
        model_receipt: Optional[Mapping[str, Any]] = None,
        schedule_label: bool = True,
    ) -> Optional[str]:
        """Append one decision row and schedule its forward label."""
        if not self.enabled or self._decisions is None:
            return None
        if str(asset or "").strip() != self.lane:
            raise ValueError(
                f"DecisionJournal lane {self.lane!r} refused decision for asset {asset!r}"
            )
        self._sequence += 1
        decision_id = (
            f"{self.source}-{self.run_id}-{self.lane}-d{self._sequence:08d}"
        )
        codes = (
            normalize_reason_codes(
                reason_codes, str(primary_reason or action or "unscored")
            )
            if reason_codes is not None
            else reason_codes_from_text(str(primary_reason or action or ""), action)
        )
        primary = str(primary_reason or (codes[-1] if codes else "unscored"))
        direction_upper = str(direction or "").upper()
        direction_code = (
            1
            if direction_upper == "CALL"
            else -1
            if direction_upper == "PUT"
            else None
        )
        row: Dict[str, Any] = {
            "schema_version": DECISION_JOURNAL_SCHEMA_VERSION,
            "decision_id": decision_id,
            "candidate_id": candidate_id,
            "run_id": self.run_id,
            "source": self.source,
            "timestamp": float(timestamp),
            "asset": asset,
            "entry_price": float(entry_price),
            "event_id": event_id,
            "reading": reading,
            "direction": direction_upper or None,
            "direction_code": direction_code,
            "trigger_level": trigger_level,
            "workflow": str(workflow or "auto"),
            "execution_policy": str(execution_policy or "signal_only"),
            "engine_mode": str(engine_mode or "manual"),
            "action": str(action or "skip"),
            "reason_codes": list(codes),
            "primary_reason": primary,
            "scores": dict(scores or {}),
            "probability_band": probability_band,
            "manual_probability": (
                None if manual_probability is None else float(manual_probability)
            ),
            "playbook": dict(playbook or {}),
            "model_opinion": dict(model_opinion or {}),
            "profile": dict(profile or {}),
            "policy": dict(policy or {}),
            "decision_source": str(decision_source or "engine"),
            "operator_note": str(operator_note or ""),
            "process_compliance": dict(process_compliance or {}),
            "candidate_rank": candidate_rank,
            "clear_winner": clear_winner,
            "signal_conflict": signal_conflict,
            "condition": dict(condition or {}),
            "outcome": None,
            "label": None,
            "pnl": None,
            "mfe": None,
            "mae": None,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "revealed_at": None,
            "context_card": dict(context_card) if context_card is not None else None,
            "model_receipt": (
                dict(model_receipt) if model_receipt is not None else None
            ),
        }
        self._decisions.write(json.dumps(row, separators=(",", ":"), default=str) + "\n")
        self._decisions.flush()
        self._candidate_ids[decision_id] = candidate_id
        if schedule_label and direction_code is not None and float(entry_price) > 0:
            self._pending[decision_id] = _PendingDecision(
                timestamp=float(timestamp),
                entry_price=float(entry_price),
                direction_code=direction_code,
                asset=self.lane,
                candidate_id=candidate_id,
            )
        return decision_id

    def write_known_label(
        self,
        decision_id: str,
        *,
        outcome: str,
        win: Optional[bool],
        label_timestamp: Optional[float] = None,
        label_expiry: Optional[float] = None,
        price: Optional[float] = None,
        delta_price: Optional[float] = None,
        expiry_seconds: int = DECISION_LABEL_SECONDS,
        missing: bool = False,
    ) -> None:
        """Append a label resolved from an external ledger (e.g. replay)."""
        if not self.enabled or self._labels is None:
            return
        row = {
            "decision_id": decision_id,
            "candidate_id": self._candidate_ids.get(decision_id),
            "asset": self.lane,
            "expiry_seconds": int(expiry_seconds),
            "label_timestamp": None if label_timestamp is None else float(label_timestamp),
            "label_expiry": None if label_expiry is None else float(label_expiry),
            "price": None if price is None else float(price),
            "delta_price": None if delta_price is None else float(delta_price),
            "win": win,
            "outcome": outcome,
            "missing": bool(missing),
        }
        self._labels.write(json.dumps(row, separators=(",", ":")) + "\n")
        self._labels.flush()
        pending = self._pending.pop(decision_id, None)
        if pending is not None:
            pending.resolved = not missing
            pending.missing = bool(missing)

    def on_tick(
        self,
        timestamp: float,
        price: float,
        *,
        asset: Optional[str] = None,
    ) -> None:
        if not self.enabled or self._labels is None or not self._pending:
            return
        if asset is not None and str(asset).strip() != self.lane:
            return
        for decision_id in list(self._pending):
            pending = self._pending[decision_id]
            if pending.asset != self.lane:
                continue
            if pending.resolved or pending.missing:
                continue
            deadline = pending.timestamp + float(pending.expiry)
            if float(timestamp) < deadline:
                continue
            if float(timestamp) - deadline <= self.max_tick_delay_seconds:
                self._write_label(decision_id, pending, deadline, timestamp, price)
                pending.resolved = True
            else:
                self._write_missing(decision_id, deadline)
                pending.missing = True
            del self._pending[decision_id]

    def close(self) -> None:
        if self._labels is not None:
            for decision_id, pending in list(self._pending.items()):
                deadline = pending.timestamp + float(pending.expiry)
                if not pending.resolved and not pending.missing:
                    self._write_missing(decision_id, deadline)
            self._labels.flush()
            self._labels.close()
            self._labels = None
        if self._decisions is not None:
            self._decisions.flush()
            self._decisions.close()
            self._decisions = None
        self._pending.clear()

    def _write_label(
        self,
        decision_id: str,
        pending: _PendingDecision,
        expiry: float,
        timestamp: float,
        price: float,
    ) -> None:
        if self._labels is None:
            return
        delta = float(price) - float(pending.entry_price)
        outcome = "draw"
        win: Optional[bool] = None
        if abs(delta) > 1e-12:
            win = pending.direction_code * delta > 0
            outcome = "win" if win else "loss"
        row = {
            "decision_id": decision_id,
            "candidate_id": pending.candidate_id
            or self._candidate_ids.get(decision_id),
            "asset": self.lane,
            "expiry_seconds": pending.expiry,
            "label_timestamp": float(timestamp),
            "label_expiry": expiry,
            "price": float(price),
            "delta_price": delta,
            "win": win,
            "outcome": outcome,
            "missing": False,
        }
        self._labels.write(json.dumps(row, separators=(",", ":")) + "\n")
        self._labels.flush()

    def _write_missing(self, decision_id: str, expiry: float) -> None:
        if self._labels is None:
            return
        row = {
            "decision_id": decision_id,
            "candidate_id": self._candidate_ids.get(decision_id),
            "asset": self.lane,
            "expiry_seconds": DECISION_LABEL_SECONDS,
            "label_expiry": expiry,
            "price": None,
            "delta_price": None,
            "win": None,
            "outcome": None,
            "missing": True,
        }
        self._labels.write(json.dumps(row, separators=(",", ":")) + "\n")
        self._labels.flush()
        self._labels.flush()


__all__ = [
    "DECISION_JOURNAL_SCHEMA_VERSION",
    "DECISION_LABEL_SECONDS",
    "DEFAULT_DECISION_REASONS",
    "DecisionJournal",
]
