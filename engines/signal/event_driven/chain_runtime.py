"""Runtime auction memory and chain policy for the event model.

The memory is part of the event engine: it is seeded from earlier stored chains,
labelled forward from every detected event, and used as a level-aware admission
knob. There is no separate calibration artifact for it.
"""

from __future__ import annotations

import json
import math
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .chain import motif_candidates
from .contract import EVENT_EXPIRY_SECONDS

CHAIN_SCHEMA_VERSION = 1
MODES = ("off", "filter", "boost")
UNKNOWN_POLICIES = ("allow", "block")


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


@dataclass(frozen=True)
class ChainSettings:
    enabled: bool = False
    mode: str = "filter"
    min_samples: int = 20
    min_prior_by_level: Mapping[int, float] = field(
        default_factory=lambda: {1: 0.55, 2: 0.57, 3: 0.59}
    )
    unknown_policy: str = "allow"
    label_expiry_seconds: int = EVENT_EXPIRY_SECONDS
    seed_enabled: bool = True
    seed_directory: str = "data/event_memory"
    seed_max_samples: int = 100
    seed_max_age_days: float = 30.0
    memory_max_events: int = 512
    memory_append: bool = True
    parent_weight: float = 20.0
    score_weight: float = 0.0
    max_adjustment: float = 0.05

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "ChainSettings":
        values = dict(raw or {})
        seed = dict(values.pop("seed", {}) or {})
        memory = dict(values.pop("memory", {}) or {})
        blend = dict(values.pop("blend", {}) or {})
        values.update(
            {
                "seed_enabled": seed.pop("enabled", True),
                "seed_directory": seed.pop("directory", "data/event_memory"),
                "seed_max_samples": seed.pop("max_seed_samples", 100),
                "seed_max_age_days": seed.pop("max_age_days", 30.0),
                "memory_max_events": memory.pop("max_events", 512),
                "memory_append": memory.pop("append", True),
                "parent_weight": blend.pop("parent_weight", 20.0),
            }
        )
        known = set(cls.__dataclass_fields__)
        unknown = set(values) - known
        if unknown:
            raise ValueError(f"Unknown chain settings: {sorted(unknown)}")
        if seed or memory or blend:
            raise ValueError("Unknown nested chain settings")
        floors = values.get("min_prior_by_level")
        if isinstance(floors, Mapping):
            values["min_prior_by_level"] = {
                int(level): float(value) for level, value in floors.items()
            }
        settings = cls(**values)
        settings.validate()
        return settings

    def validate(self) -> None:
        if self.mode not in MODES:
            raise ValueError(f"chain.mode must be one of {MODES}")
        if self.unknown_policy not in UNKNOWN_POLICIES:
            raise ValueError(
                f"chain.unknown_policy must be one of {UNKNOWN_POLICIES}"
            )
        if self.min_samples < 1:
            raise ValueError("chain.min_samples must be >= 1")
        if self.label_expiry_seconds != EVENT_EXPIRY_SECONDS:
            raise ValueError(
                "chain.label_expiry_seconds follows the event contract and must "
                f"be {EVENT_EXPIRY_SECONDS}"
            )
        if self.seed_max_samples < 0 or self.seed_max_age_days < 0:
            raise ValueError("chain seed limits must be non-negative")
        if self.memory_max_events < 1:
            raise ValueError("chain.memory.max_events must be >= 1")
        if self.parent_weight < 0:
            raise ValueError("chain.blend.parent_weight must be >= 0")
        for level, value in self.min_prior_by_level.items():
            if not 0.0 <= float(value) <= 1.0:
                raise ValueError("chain levels must be in [0, 1]")

    def to_mapping(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "mode": self.mode,
            "min_samples": self.min_samples,
            "min_prior_by_level": {
                str(level): value
                for level, value in sorted(self.min_prior_by_level.items())
            },
            "unknown_policy": self.unknown_policy,
            "label_expiry_seconds": self.label_expiry_seconds,
            "seed": {
                "enabled": self.seed_enabled,
                "directory": self.seed_directory,
                "max_seed_samples": self.seed_max_samples,
                "max_age_days": self.seed_max_age_days,
            },
            "memory": {
                "max_events": self.memory_max_events,
                "append": self.memory_append,
            },
            "blend": {"parent_weight": self.parent_weight},
            "score_weight": self.score_weight,
            "max_adjustment": self.max_adjustment,
        }

    def threshold_for(self, level: int) -> float:
        try:
            current = max(1, int(level))
        except (TypeError, ValueError):
            current = 1
        if current in self.min_prior_by_level:
            return float(self.min_prior_by_level[current])
        defined = [
            float(value)
            for key, value in sorted(self.min_prior_by_level.items())
            if key <= current
        ]
        return defined[-1] if defined else 0.5


@dataclass
class MemoryNode:
    key: str
    order: int
    seed_n: int = 0
    seed_wins: float = 0.0
    live_n: int = 0
    live_wins: int = 0
    assets: Counter = field(default_factory=Counter)
    last_seen: Optional[float] = None

    @property
    def n(self) -> int:
        return self.seed_n + self.live_n

    @property
    def wins(self) -> float:
        return self.seed_wins + self.live_wins


class MotifMemory:
    """In-memory motif hierarchy with seed/live counts and parent shrinkage."""

    def __init__(self, settings: ChainSettings) -> None:
        self.settings = settings
        self.nodes: Dict[str, MemoryNode] = {}
        self.parents: Dict[str, Optional[str]] = {}
        self.base_n = 0
        self.base_wins = 0

    @property
    def base_rate(self) -> float:
        return (self.base_wins / self.base_n) if self.base_n else 0.5

    def add_chain(
        self,
        chain: Mapping[str, Any],
        win: bool,
        *,
        asset: str,
        timestamp: float,
        seed: bool = False,
    ) -> None:
        if not chain:
            return
        candidates = motif_candidates(chain)
        seen_keys: set = set()
        for index, (order, key) in enumerate(candidates):
            if key in seen_keys:
                continue
            seen_keys.add(key)
            node = self.nodes.setdefault(key, MemoryNode(key=key, order=order))
            if seed:
                node.seed_n += 1
                node.seed_wins += 1.0 if win else 0.0
            else:
                node.live_n += 1
                node.live_wins += 1 if win else 0
            node.assets[asset] += 1
            node.last_seen = max(node.last_seen or timestamp, timestamp)
            parent = candidates[index + 1][1] if index + 1 < len(candidates) else None
            self.parents[key] = parent
        self.base_n += 1
        self.base_wins += 1 if win else 0

    def cap_seed(self, max_samples: int) -> None:
        if max_samples <= 0:
            for node in self.nodes.values():
                node.seed_n = 0
                node.seed_wins = 0.0
            return
        for node in self.nodes.values():
            if node.seed_n > max_samples:
                scale = max_samples / node.seed_n
                node.seed_n = max_samples
                node.seed_wins *= scale

    def prior(
        self, chain: Mapping[str, Any], base_rate: Optional[float] = None
    ) -> Tuple[float, Optional[str], int]:
        base = self.base_rate if base_rate is None else float(base_rate)
        for _, key in motif_candidates(chain):
            node = self.nodes.get(key)
            if node is not None and node.n >= self.settings.min_samples:
                return self._blend(key, base), key, node.n
        return base, None, 0

    def _blend(self, key: str, base: float, _seen: Optional[set] = None) -> float:
        seen = _seen or set()
        if key in seen:
            return base
        seen.add(key)
        node = self.nodes.get(key)
        if node is None:
            return base
        parent_key = self.parents.get(key)
        parent_prior = (
            self._blend(parent_key, base, seen) if parent_key else base
        )
        weight = float(self.settings.parent_weight)
        if node.n + weight <= 0:
            return parent_prior
        return (node.wins + weight * parent_prior) / (node.n + weight)


class ChainStore:
    """Append-only stored chains per asset."""

    def __init__(self, directory: str | Path, source: str = "live") -> None:
        self.root = Path(directory)
        self.source = source
        self._seen: Dict[str, set] = {}

    def path(self, asset: str) -> Path:
        return self.root / self.source / asset / "chains.jsonl"

    def load(self, asset: str, max_age_days: float) -> List[Dict[str, Any]]:
        path = self.path(asset)
        if not path.exists():
            return []
        cutoff = None
        if max_age_days > 0:
            import time

            cutoff = time.time() - max_age_days * 86400.0
        rows: List[Dict[str, Any]] = []
        seen = self._seen.setdefault(asset, set())
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if cutoff is not None and float(row.get("timestamp", 0)) < cutoff:
                    continue
                if row.get("missing"):
                    continue
                rows.append(row)
                seen.add(self._key(row))
        return rows

    def append(self, asset: str, row: Mapping[str, Any]) -> bool:
        key = self._key(row)
        seen = self._seen.setdefault(asset, set())
        if key in seen:
            return False
        path = self.path(asset)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(dict(row), separators=(",", ":")) + "\n")
            handle.flush()
        seen.add(key)
        return True

    @staticmethod
    def _key(row: Mapping[str, Any]) -> Tuple[Any, ...]:
        return (
            row.get("run_id"),
            round(float(row.get("timestamp", 0.0)), 3),
            row.get("event_id"),
            row.get("event_direction"),
        )


@dataclass
class PendingLabel:
    asset: str
    run_id: Optional[str]
    timestamp: float
    expiry_seconds: int
    entry_price: float
    direction: int
    chain: Mapping[str, Any]
    event_id: int
    event_direction: int
    tags: str

    @property
    def deadline(self) -> float:
        return self.timestamp + self.expiry_seconds


class ForwardLabeler:
    """Resolve event outcomes at expiry without lookahead."""

    def __init__(self, max_tick_delay_seconds: float = 2.0) -> None:
        self.max_tick_delay_seconds = float(max_tick_delay_seconds)
        self._pending: List[PendingLabel] = []
        self._seen: set = set()

    def register(self, label: PendingLabel) -> None:
        key = (
            label.run_id,
            round(label.timestamp, 3),
            label.event_id,
            label.event_direction,
        )
        if key in self._seen:
            return
        self._seen.add(key)
        self._pending.append(label)

    def resolve(
        self, now: float, price: float
    ) -> List[Dict[str, Any]]:
        resolved: List[Dict[str, Any]] = []
        keep: List[PendingLabel] = []
        for label in self._pending:
            if now < label.deadline:
                keep.append(label)
                continue
            if now - label.deadline > self.max_tick_delay_seconds or price <= 0:
                resolved.append(
                    self._row(label, price, win=None, missing=True)
                )
                continue
            delta = float(price) - float(label.entry_price)
            win = delta * int(label.direction) > 0
            resolved.append(
                self._row(label, price, win=win, missing=False, delta=delta)
            )
        self._pending = keep
        return resolved

    def flush(self, now: float) -> List[Dict[str, Any]]:
        resolved = [
            self._row(label, 0.0, win=None, missing=True) for label in self._pending
        ]
        self._pending = []
        return resolved

    @staticmethod
    def _row(
        label: PendingLabel,
        price: float,
        *,
        win: Optional[bool],
        missing: bool,
        delta: float = 0.0,
    ) -> Dict[str, Any]:
        return {
            "schema_version": CHAIN_SCHEMA_VERSION,
            "source": "live",
            "run_id": label.run_id,
            "asset": label.asset,
            "timestamp": label.timestamp,
            "event_id": label.event_id,
            "event_direction": label.event_direction,
            "tags": label.tags,
            "motif_1": label.chain.get("motif_1"),
            "motif_2": label.chain.get("motif_2"),
            "motif_3": label.chain.get("motif_3"),
            "motif_1_bare": label.chain.get("motif_1_bare"),
            "motif_2_bare": label.chain.get("motif_2_bare"),
            "motif_3_bare": label.chain.get("motif_3_bare"),
            "motif_event": label.chain.get("motif_event"),
            "label_expiry_seconds": label.expiry_seconds,
            "entry_price": label.entry_price,
            "resolved_price": float(price),
            "delta_price": float(delta),
            "win": win,
            "missing": bool(missing),
        }


@dataclass(frozen=True)
class ChainDecision:
    allowed: bool
    reason: str
    prior: float
    threshold: float
    node: Optional[str]
    samples: int
    adjustment: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "prior": round(self.prior, 6),
            "threshold": round(self.threshold, 6),
            "node": self.node,
            "samples": self.samples,
            "adjustment": round(self.adjustment, 6),
        }


class ChainPolicy:
    """Level-aware filter/boost driven by the live memory."""

    def __init__(self, settings: ChainSettings, memory: MotifMemory) -> None:
        self.settings = settings
        self.memory = memory

    def evaluate(self, chain: Mapping[str, Any], level: int) -> ChainDecision:
        base = self.memory.base_rate
        threshold = self.settings.threshold_for(level)
        if not self.settings.enabled or self.settings.mode == "off":
            return ChainDecision(True, "chain_disabled", base, threshold, None, 0)
        prior, node, samples = self.memory.prior(chain, base)
        if samples < self.settings.min_samples:
            if self.settings.unknown_policy == "block":
                return ChainDecision(
                    False, "chain_table_unknown", prior, threshold, node, samples
                )
            return ChainDecision(True, "chain_unknown_allowed", prior, threshold, node, samples)
        if self.settings.mode == "filter" and prior < threshold:
            return ChainDecision(
                False, "chain_prior_below_floor", prior, threshold, node, samples
            )
        adjustment = 0.0
        if self.settings.mode == "boost":
            adjustment = _clamp(
                self.settings.score_weight * (prior - base),
                -self.settings.max_adjustment,
                self.settings.max_adjustment,
            )
        return ChainDecision(
            True, "chain_passed", prior, threshold, node, samples, adjustment
        )


def load_seed(
    settings: ChainSettings, asset: str, source: str = "live"
) -> Tuple[ChainStore, MotifMemory, List[Dict[str, Any]]]:
    store = ChainStore(settings.seed_directory, source=source)
    memory = MotifMemory(settings)
    rows: List[Dict[str, Any]] = []
    if settings.seed_enabled:
        rows = store.load(asset, settings.seed_max_age_days)
        for row in rows:
            memory.add_chain(
                row,
                bool(row.get("win")),
                asset=asset,
                timestamp=float(row.get("timestamp", 0.0)),
                seed=True,
            )
        memory.cap_seed(settings.seed_max_samples)
    return store, memory, rows


__all__ = [
    "CHAIN_SCHEMA_VERSION",
    "ChainDecision",
    "ChainPolicy",
    "ChainSettings",
    "ChainStore",
    "ForwardLabeler",
    "MemoryNode",
    "PendingLabel",
    "load_seed",
]
