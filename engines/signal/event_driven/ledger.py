"""Candidate ledger: one row per candidate, including rejections.

The ledger is append-only and streamed so long sessions never truncate. Labels
are resolved tick by tick at the four event expiries, which makes every
rejected candidate a settled ghost trade and lets the reports measure winners
we refused.

Files, under ``{root}/{source}/{run_id}/lanes/{lane}/``:

- ``candidates.jsonl``: one row per candidate at decision time.
- ``labels.jsonl``: one row per candidate and expiry once resolved.
- ``ledger.json``: source, run id, schema and creation time.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, TextIO

from engines.risk.bust import wilson_interval

from .context_card import CONTEXT_CARD_SCHEMA_VERSION
from .feature_schema import FEATURE_NAMES, FEATURE_SCHEMA_VERSION
from .labels import EXPIRY_SECONDS

LEDGER_SCHEMA_VERSION = 3


@dataclass
class _Pending:
    timestamp: float
    entry_price: float
    direction: Optional[int]
    pip_size: float
    asset: str = ""
    resolved: Dict[int, bool] = field(default_factory=dict)
    missing: set = field(default_factory=set)


class CandidateLedger:
    """Stream candidate rows and resolve their forward labels."""

    def __init__(
        self,
        *,
        source: str,
        run_id: str,
        root: Path,
        settings_hash: Optional[str] = None,
        max_tick_delay_seconds: float = 2.0,
        enabled: bool = True,
        assets: Sequence[str] = (),
        lane: Optional[str] = None,
        feature_schema_version: str = FEATURE_SCHEMA_VERSION,
        context_card_schema_version: str = CONTEXT_CARD_SCHEMA_VERSION,
    ) -> None:
        if not source:
            raise ValueError("Ledger source is required")
        if not run_id:
            raise ValueError("Ledger run_id is required")
        asset_values = [str(item) for item in assets if str(item or "").strip()]
        if lane is not None:
            lane_value = str(lane).strip()
            if not lane_value:
                raise ValueError("Ledger lane must be non-empty")
            if asset_values and any(value != lane_value for value in asset_values):
                raise ValueError(
                    "CandidateLedger is single-lane; lane "
                    f"{lane_value!r} conflicts with assets {sorted(set(asset_values))!r}"
                )
        else:
            unique = sorted(set(asset_values))
            if len(unique) != 1:
                raise ValueError(
                    "CandidateLedger requires exactly one lane/asset; "
                    "use one ledger per lane"
                )
            lane_value = unique[0]
        self.source = source
        self.run_id = run_id
        self.root = Path(root)
        self.lane = lane_value
        self.settings_hash = settings_hash
        self.max_tick_delay_seconds = float(max_tick_delay_seconds)
        self.enabled = bool(enabled)
        self.feature_schema_version = str(feature_schema_version)
        self.context_card_schema_version = str(context_card_schema_version)
        # One working directory per lane; kept local so engines.signal does
        # not import engines.storage (architecture boundary).
        self.directory = (
            self.root / source / run_id / "lanes" / str(self.lane)
        )
        self._sequence = 0
        self._pending: Dict[str, _Pending] = {}
        self._candidates: Optional[TextIO] = None
        self._labels: Optional[TextIO] = None
        if self.enabled:
            self.directory.mkdir(parents=True, exist_ok=True)
            self._candidates = (self.directory / "candidates.jsonl").open(
                "a", encoding="utf-8"
            )
            self._labels = (self.directory / "labels.jsonl").open(
                "a", encoding="utf-8"
            )
            metadata = {
                "ledger_schema_version": LEDGER_SCHEMA_VERSION,
                "layout": "per_lane_v1",
                "feature_schema_version": self.feature_schema_version,
                "context_card_schema_version": self.context_card_schema_version,
                "source": source,
                "run_id": run_id,
                "lane": self.lane,
                "settings_hash": settings_hash,
                "assets": [self.lane],
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            (self.directory / "ledger.json").write_text(
                json.dumps(metadata, indent=2) + "\n", encoding="utf-8"
            )

    @property
    def candidate_count(self) -> int:
        return self._sequence

    def record(
        self,
        *,
        timestamp: float,
        asset: str,
        entry_price: float,
        pip_size: float,
        event_id: int,
        event_direction: int,
        reading: str,
        direction: Optional[str],
        score: Optional[float],
        probability: Optional[float],
        calibrated: bool,
        level: int,
        min_score: float,
        admitted: bool,
        reason: str,
        features: Mapping[str, float],
        available_features: Iterable[str],
        levels: Optional[Mapping[str, float]] = None,
        regime: Optional[str] = None,
        reentry_chain: Optional[str] = None,
        sequence: Optional[Mapping[str, object]] = None,
        trigger_level: Optional[str] = None,
        directional_probability: Optional[float] = None,
        filter_raw_score: Optional[float] = None,
        filter_probability: Optional[float] = None,
        model_features: Optional[Mapping[str, float]] = None,
        path_ticks: Optional[Sequence[Mapping[str, object]]] = None,
        path_context: Optional[Mapping[str, object]] = None,
        context_card: Optional[Mapping[str, object]] = None,
        playbook_decision: Optional[Mapping[str, object]] = None,
        v5_features: Optional[Mapping[str, object]] = None,
        model_receipt: Optional[Mapping[str, object]] = None,
    ) -> Optional[str]:
        """Append one candidate row and schedule its labels."""
        if not self.enabled or self._candidates is None:
            return None
        if str(asset or "").strip() != self.lane:
            raise ValueError(
                f"CandidateLedger lane {self.lane!r} refused candidate for asset {asset!r}"
            )
        self._sequence += 1
        candidate_id = (
            f"{self.source}-{self.run_id}-{self.lane}-{self._sequence:08d}"
        )
        direction_code = (
            -1 if str(direction).upper() == "PUT" else 1
            if str(direction).upper() == "CALL"
            else None
        )
        available = set(available_features)
        row = {
            "ledger_schema_version": LEDGER_SCHEMA_VERSION,
            "feature_schema_version": self.feature_schema_version,
            "candidate_id": candidate_id,
            "timestamp": float(timestamp),
            "asset": asset,
            "source": self.source,
            "run_id": self.run_id,
            "settings_hash": self.settings_hash,
            "entry_price": float(entry_price),
            "pip_size": float(pip_size),
            "event_id": int(event_id),
            "event_direction": int(event_direction),
            "reading": reading,
            "direction": direction,
            "direction_code": direction_code,
            "score": None if score is None else float(score),
            "probability": None if probability is None else float(probability),
            "calibrated": bool(calibrated),
            "level": int(level),
            "min_score": float(min_score),
            "admitted": bool(admitted),
            "reason": reason,
            # Feature values in canonical order; null means unavailable.
            "features": [
                float(features[name]) if name in available else None
                for name in FEATURE_NAMES
            ],
            "available_features": sorted(available),
            "levels": {name: float(value) for name, value in (levels or {}).items()},
            "trigger_level": trigger_level,
            "directional_probability": (
                None if directional_probability is None else float(directional_probability)
            ),
            "filter_raw_score": (
                None if filter_raw_score is None else float(filter_raw_score)
            ),
            "filter_probability": (
                None if filter_probability is None else float(filter_probability)
            ),
            "model_features": (
                None
                if model_features is None
                else {
                    str(name): (None if value is None else float(value))
                    for name, value in model_features.items()
                }
            ),
            "v5_features": (
                None
                if v5_features is None
                else dict(v5_features)
            ),
            "model_receipt": (
                None if model_receipt is None else dict(model_receipt)
            ),
            "path_ticks": [dict(tick) for tick in (path_ticks or [])],
            "path_context": dict(path_context or {}),
            "regime": regime,
            "reentry_chain": reentry_chain,
            "sequence": dict(sequence) if sequence is not None else None,
            "context_card": (
                None if context_card is None else dict(context_card)
            ),
            "playbook_decision": (
                None if playbook_decision is None else dict(playbook_decision)
            ),
        }
        self._candidates.write(json.dumps(row, separators=(",", ":")) + "\n")
        self._candidates.flush()
        if direction_code is not None:
            self._pending[candidate_id] = _Pending(
                timestamp=float(timestamp),
                entry_price=float(entry_price),
                direction=direction_code,
                pip_size=float(pip_size),
                asset=self.lane,
            )
        return candidate_id

    def on_tick(
        self,
        timestamp: float,
        price: float,
        *,
        asset: Optional[str] = None,
    ) -> None:
        """Resolve any labels whose expiry has been reached or passed."""
        if not self.enabled or self._labels is None or not self._pending:
            return
        if asset is not None and str(asset).strip() != self.lane:
            return
        for candidate_id in list(self._pending):
            pending = self._pending[candidate_id]
            if pending.asset != self.lane:
                continue
            for expiry in EXPIRY_SECONDS:
                if expiry in pending.resolved or expiry in pending.missing:
                    continue
                deadline = pending.timestamp + expiry
                if timestamp < deadline:
                    continue
                if timestamp - deadline <= self.max_tick_delay_seconds:
                    self._write_label(candidate_id, pending, expiry, timestamp, price)
                    pending.resolved[expiry] = True
                else:
                    self._write_missing(candidate_id, expiry, pending=pending)
                    pending.missing.add(expiry)
            if len(pending.resolved) + len(pending.missing) == len(EXPIRY_SECONDS):
                del self._pending[candidate_id]

    def close(self) -> None:
        """Resolve whatever remains as missing and close the files."""
        if self._labels is not None:
            for candidate_id, pending in list(self._pending.items()):
                for expiry in EXPIRY_SECONDS:
                    if expiry in pending.resolved or expiry in pending.missing:
                        continue
                    self._write_missing(candidate_id, expiry, pending=pending)
            self._labels.flush()
            self._labels.close()
            self._labels = None
        if self._candidates is not None:
            self._candidates.close()
            self._candidates = None
        self._pending.clear()

    def _write_label(
        self,
        candidate_id: str,
        pending: _Pending,
        expiry: int,
        timestamp: float,
        price: float,
    ) -> None:
        if self._labels is None:
            return
        delta_price = float(price) - pending.entry_price
        delta_pips = delta_price / pending.pip_size if pending.pip_size > 0 else 0.0
        win = None
        if pending.direction is not None and delta_pips != 0.0:
            win = pending.direction * delta_pips > 0
        row = {
            "candidate_id": candidate_id,
            "asset": self.lane,
            "expiry": int(expiry),
            "label_timestamp": float(timestamp),
            "price": float(price),
            "delta_price": delta_price,
            "delta_pips": delta_pips,
            "win": win,
            "missing": False,
        }
        self._labels.write(json.dumps(row, separators=(",", ":")) + "\n")
        self._labels.flush()

    def _write_missing(
        self,
        candidate_id: str,
        expiry: int,
        *,
        pending: Optional[_Pending] = None,
    ) -> None:
        if self._labels is None:
            return
        row = {
            "candidate_id": candidate_id,
            "asset": self.lane,
            "expiry": int(expiry),
            "label_expiry": float(pending.timestamp) + float(expiry)
            if pending is not None
            else None,
            "win": None,
            "missing": True,
        }
        self._labels.write(json.dumps(row, separators=(",", ":")) + "\n")
        self._labels.flush()




__all__ = [
    "CandidateLedger",
    "LEDGER_SCHEMA_VERSION",
    "wilson_interval",
]
