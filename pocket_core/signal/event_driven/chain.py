"""Auction event memory and motif lookup.

The event model records every detected event, traded or not, and derives a
compact chain context: the previous event ids, their age, run length, recent
event density and a few context tags. The same function builds motif keys for
offline statistics and for runtime lookup, so the measurement and the model
cannot drift.

The motif table is a hierarchy: three-event + context, two-event + context,
one-event + context, then the event itself. A lookup walks down until it finds a
node with enough samples.
"""

from __future__ import annotations

import json
import math
from collections import Counter, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Deque, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .feature_schema import FEATURE_NAMES

MEMORY_SIZE = 32
MIN_MOTIF_SAMPLES = 20
SHRINK_STRENGTH = 30.0
MOTIF_SCHEMA_VERSION = 1


def feature_map(values: Sequence[Optional[float]]) -> Dict[str, float]:
    """Return the canonical feature vector as a name -> value mapping."""
    out: Dict[str, float] = {}
    for index, name in enumerate(FEATURE_NAMES):
        if index >= len(values):
            break
        value = values[index]
        if value is not None:
            out[name] = float(value)
    return out


def context_tags(features: Mapping[str, float]) -> str:
    """Compact, interpretable tags: location | momentum | leader."""
    zone = features.get("zone_3")
    range_pos = features.get("range_pos_8")
    accel = features.get("accel_8")
    control = features.get("control_z_1h")

    if (range_pos is not None and range_pos >= 0.85) or (
        zone is not None and zone >= 6
    ):
        location = "high"
    elif (range_pos is not None and range_pos <= 0.15) or (
        zone is not None and zone <= 1
    ):
        location = "low"
    else:
        location = "value"

    if accel is None or abs(accel) < 0.02:
        momentum = "flat"
    else:
        momentum = "up" if accel > 0 else "down"

    if control is None or abs(control) < 1.0:
        leader = "none"
    else:
        leader = "up" if control > 0 else "down"

    return f"{location}|{momentum}|{leader}"


@dataclass(frozen=True)
class EventRecord:
    asset: str
    timestamp: float
    event_id: int
    direction: int
    tags: str


@dataclass
class EventChainMemory:
    """Per-asset rolling history of detected auction events."""

    size: int = MEMORY_SIZE
    _history: Dict[str, Deque[EventRecord]] = field(default_factory=dict)

    def history(self, asset: str) -> List[EventRecord]:
        return list(self._history.get(asset, ()))

    def features(
        self,
        *,
        asset: str,
        event_id: int,
        direction: int,
        timestamp: float,
        tags: str,
    ) -> Dict[str, Any]:
        history = list(self._history.get(asset, ()))
        prev = history[-1] if history else None
        prev2 = history[-2] if len(history) >= 2 else None
        prev3 = history[-3] if len(history) >= 3 else None

        run_length = 1
        for record in reversed(history):
            if record.event_id != event_id:
                break
            run_length += 1

        events_5m = sum(1 for record in history if timestamp - record.timestamp <= 300)
        events_15m = sum(
            1 for record in history if timestamp - record.timestamp <= 900
        )
        keys = motif_keys(
            event_id=event_id,
            tags=tags,
            prev=prev,
            prev2=prev2,
            prev3=prev3,
        )
        return {
            "event_id": int(event_id),
            "direction": int(direction),
            "tags": tags,
            "prev_event_id": prev.event_id if prev else None,
            "prev_direction": prev.direction if prev else None,
            "prev_age_seconds": (
                round(timestamp - prev.timestamp, 3) if prev else None
            ),
            "prev2_event_id": prev2.event_id if prev2 else None,
            "prev3_event_id": prev3.event_id if prev3 else None,
            "run_length": run_length,
            "events_5m": events_5m,
            "events_15m": events_15m,
            **keys,
        }

    def observe(self, record: EventRecord) -> None:
        history = self._history.setdefault(record.asset, deque(maxlen=self.size))
        history.append(record)

    def observe_event(
        self,
        *,
        asset: str,
        event_id: int,
        direction: int,
        timestamp: float,
        tags: str,
    ) -> None:
        self.observe(
            EventRecord(
                asset=asset,
                timestamp=float(timestamp),
                event_id=int(event_id),
                direction=int(direction),
                tags=tags,
            )
        )

    def reset(self) -> None:
        self._history.clear()


def motif_keys(
    *,
    event_id: int,
    tags: str,
    prev: Optional[EventRecord],
    prev2: Optional[EventRecord],
    prev3: Optional[EventRecord] = None,
) -> Dict[str, Optional[str]]:
    """Return the hierarchy keys for this event, most specific first."""
    key3 = (
        f"{prev2.event_id}>{prev.event_id}>{event_id}"
        if prev2 is not None and prev is not None
        else None
    )
    key2 = f"{prev.event_id}>{event_id}" if prev is not None else None
    key1 = str(event_id)
    return {
        "motif_3": f"{key3}|{tags}" if key3 else None,
        "motif_3_bare": key3,
        "motif_2": f"{key2}|{tags}" if key2 else None,
        "motif_2_bare": key2,
        "motif_1": f"{key1}|{tags}",
        "motif_1_bare": key1,
        "motif_event": key1,
    }


def motif_candidates(features: Mapping[str, Any]) -> List[Tuple[int, str]]:
    """Ordered lookup keys, most specific first."""
    out: List[Tuple[int, str]] = []
    # Prefer the richer story with context, then the same order without
    # context, then drop an order. This keeps the strong two-event motif
    # visible even when context splits it into thin cells.
    for order, names in (
        (3, ("motif_3", "motif_3_bare")),
        (2, ("motif_2", "motif_2_bare")),
        (1, ("motif_1", "motif_1_bare")),
    ):
        for name in names:
            value = features.get(name)
            if value:
                out.append((order, str(value)))
    event_id = features.get("event_id") or features.get("motif_event")
    if event_id is not None:
        out.append((0, str(event_id)))
    return out


def _wilson(wins: int, total: int, z: float = 1.96) -> Tuple[float, float]:
    from pocket_core.risk.bust import wilson_interval

    return wilson_interval(wins, total, z)


def _shrink(wins: int, total: int, prior: float, strength: float) -> float:
    if total <= 0:
        return prior
    return (wins + prior * strength) / (total + strength)


def _payout_ev(rate: float, payout: float) -> float:
    return rate * payout - (1.0 - rate)


@dataclass
class MotifNode:
    key: str
    order: int
    n: int = 0
    wins: int = 0
    assets: Counter = field(default_factory=Counter)
    last_seen: Optional[float] = None

    def to_dict(self, prior: float, payout: float) -> Dict[str, Any]:
        low, high = _wilson(self.wins, self.n)
        shrunk = _shrink(self.wins, self.n, prior, SHRINK_STRENGTH)
        return {
            "key": self.key,
            "order": self.order,
            "n": self.n,
            "wins": self.wins,
            "win_rate": (self.wins / self.n) if self.n else None,
            "win_rate_low": low,
            "win_rate_high": high,
            "shrunk_win_rate": shrunk,
            "ev": _payout_ev(shrunk, payout),
            "ev_low": _payout_ev(low, payout) if self.n else None,
            "assets": dict(self.assets),
            "last_seen": self.last_seen,
        }


def build_motif_nodes(
    rows: Iterable[Mapping[str, Any]],
    *,
    payout: float = 0.87,
) -> Dict[str, MotifNode]:
    """Build motif nodes from labelled event rows (one row per event)."""
    by_asset: Dict[str, List[Mapping[str, Any]]] = {}
    for row in rows:
        if row.get("win") is None or row.get("event_id") is None:
            continue
        by_asset.setdefault(str(row.get("asset")), []).append(row)

    nodes: Dict[str, MotifNode] = {}
    for asset, asset_rows in by_asset.items():
        ordered = sorted(asset_rows, key=lambda item: float(item["timestamp"]))
        history: List[EventRecord] = []
        for row in ordered:
            features = row.get("feature_values")
            if features is None:
                features = feature_map(row.get("features") or [])
            tags = str(row.get("tags") or context_tags(features))
            event_id = int(row["event_id"])
            timestamp = float(row["timestamp"])
            prev = history[-1] if history else None
            prev2 = history[-2] if len(history) >= 2 else None
            prev3 = history[-3] if len(history) >= 3 else None
            keys = motif_keys(
                event_id=event_id,
                tags=tags,
                prev=prev,
                prev2=prev2,
                prev3=prev3,
            )
            win = bool(row["win"])
            for order, names in (
                (3, ("motif_3", "motif_3_bare")),
                (2, ("motif_2", "motif_2_bare")),
                (1, ("motif_1", "motif_1_bare")),
            ):
                for name in names:
                    key = keys.get(name)
                    if not key:
                        continue
                    node = nodes.setdefault(key, MotifNode(key=key, order=order))
                    node.n += 1
                    node.wins += 1 if win else 0
                    node.assets[asset] += 1
                    node.last_seen = max(node.last_seen or timestamp, timestamp)
            history.append(
                EventRecord(
                    asset=asset,
                    timestamp=timestamp,
                    event_id=event_id,
                    direction=int(row.get("event_direction") or 0),
                    tags=tags,
                )
            )
            if len(history) > MEMORY_SIZE:
                history.pop(0)
    return nodes


def build_motif_table(
    rows: Iterable[Mapping[str, Any]],
    *,
    payout: float = 0.87,
    min_samples: int = MIN_MOTIF_SAMPLES,
) -> Dict[str, Any]:
    rows_list = list(rows)
    nodes = build_motif_nodes(rows_list, payout=payout)
    total = sum(1 for row in rows_list if row.get("win") is not None)
    wins = sum(1 for row in rows_list if row.get("win") is True)
    prior = (wins / total) if total else 0.5
    node_payload = {
        key: node.to_dict(prior, payout)
        for key, node in nodes.items()
        if node.n >= min_samples
    }
    return {
        "schema_version": MOTIF_SCHEMA_VERSION,
        "payout": float(payout),
        "min_samples": int(min_samples),
        "base_rate": prior,
        "events": total,
        "nodes": node_payload,
        "orders": {
            str(order): sum(1 for node in nodes.values() if node.order == order)
            for order in (3, 2, 1, 0)
        },
    }


class MotifTable:
    """Loaded motif hierarchy with backoff lookup."""

    def __init__(self, payload: Mapping[str, Any]) -> None:
        self.payload = dict(payload)
        self.nodes: Dict[str, Dict[str, Any]] = dict(payload.get("nodes") or {})
        self.base_rate = float(payload.get("base_rate", 0.5) or 0.5)
        self.min_samples = int(payload.get("min_samples", MIN_MOTIF_SAMPLES))

    @classmethod
    def load(cls, path: str | Path) -> "MotifTable":
        return cls(json.loads(Path(path).read_text(encoding="utf-8")))

    def lookup(self, features: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        for order, key in motif_candidates(features):
            node = self.nodes.get(key)
            if node is not None and int(node.get("n", 0)) >= self.min_samples:
                return dict(node)
        return None

    def prior(self, features: Mapping[str, Any]) -> float:
        node = self.lookup(features)
        if node is None:
            return self.base_rate
        return float(node.get("shrunk_win_rate") or self.base_rate)


__all__ = [
    "EventChainMemory",
    "EventRecord",
    "MIN_MOTIF_SAMPLES",
    "MOTIF_SCHEMA_VERSION",
    "MotifNode",
    "MotifTable",
    "build_motif_nodes",
    "build_motif_table",
    "context_tags",
    "feature_map",
    "motif_candidates",
    "motif_keys",
]
