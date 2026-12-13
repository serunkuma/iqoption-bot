"""Asset registry: the name is the identity, the ``active_id`` is a wire detail.

The broker addresses instruments by a numeric ``active_id``. Humans, settings,
calibration files, package manifests, and dataset partitions all address them by
name (``BTCUSD_otc``). This module is the single place that translates between
the two.

The registry is written by ``tools history_data assets`` from a captured
instrument catalogue. It is never guessed.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

DEFAULT_REGISTRY_PATH = "asset_names.json"

#: Tokens that may appear on a broker name without changing the identity.
ALLOWED_EXTRA_TOKENS = frozenset({"op"})


def name_tokens(value: str) -> frozenset[str]:
    """Split a broker name into lowercase tokens.

    ``BTCUSD-OTC-op`` → ``{"btcusd", "otc", "op"}``.
    """

    parts = []
    current = ""
    for char in str(value):
        if char.isalnum():
            current += char.casefold()
        elif current:
            parts.append(current)
            current = ""
    if current:
        parts.append(current)
    return frozenset(parts)


def normalize_asset_name(value: str) -> str:
    """Strict form used for exact comparison: lowercase alphanumerics only."""

    return "".join(char for char in str(value).casefold() if char.isalnum())


def match_score(candidate: str, symbol: str) -> float:
    """How completely ``candidate`` covers ``symbol``, from 0 to 1.

    The symbol's tokens must all be present. A candidate carrying an unrelated
    token (``BTCUSD-XL`` for ``BTCUSD_otc``) scores zero rather than partial,
    because those are different instruments.
    """

    wanted = name_tokens(symbol)
    found = name_tokens(candidate)
    if not wanted or not found:
        return 0.0
    if not found.issubset(wanted | ALLOWED_EXTRA_TOKENS):
        return 0.0
    return len(found & wanted) / len(wanted)


def names_match(left: str, right: str) -> bool:
    """True only when the candidate covers every token of the symbol.

    ``BTCUSD-OTC-op`` matches ``BTCUSD_otc``. ``BTCUSD`` does not, because it
    omits the ``otc`` token — those are different instruments.
    """

    return match_score(left, right) >= 1.0


@dataclass(frozen=True)
class AssetInfo:
    """One instrument."""

    active_id: str
    name: str
    display_name: str = ""
    type: str = ""
    is_open: Optional[bool] = None

    @property
    def label(self) -> str:
        return self.display_name or self.name


def _as_bool(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    return None


def parse_entry(active_id: Any, value: Any) -> AssetInfo:
    """Parse one registry entry.

    A plain string is the legacy shape and is read as the name. An object may
    carry ``name``, ``display_name``, ``type`` and ``is_open``.
    """

    key = str(active_id).strip()
    if not key:
        raise ValueError("asset registry key must not be empty")

    if isinstance(value, str):
        name = value.strip()
        if not name:
            raise ValueError(f"asset registry entry {key!r} has an empty name")
        return AssetInfo(active_id=key, name=name)

    if isinstance(value, Mapping):
        name = str(value.get("name", "")).strip()
        if not name:
            raise ValueError(f"asset registry entry {key!r} has no name")
        return AssetInfo(
            active_id=key,
            name=name,
            display_name=str(value.get("display_name", "") or "").strip(),
            type=str(value.get("type", "") or "").strip(),
            is_open=_as_bool(value.get("is_open")),
        )

    raise ValueError(f"asset registry entry {key!r} must be a string or object")


class AssetRegistry:
    """Bidirectional ``active_id`` ↔ name lookup."""

    def __init__(self, entries: Iterable[AssetInfo] = ()) -> None:
        self._by_id: dict[str, AssetInfo] = {}
        self._entries: list[AssetInfo] = []
        for entry in entries:
            self.add(entry)

    # -- construction ------------------------------------------------------

    def add(self, entry: AssetInfo) -> None:
        if entry.active_id not in self._by_id:
            self._entries.append(entry)
        self._by_id[entry.active_id] = entry

    @classmethod
    def empty(cls) -> "AssetRegistry":
        return cls()

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> "AssetRegistry":
        if not isinstance(payload, Mapping):
            raise ValueError("asset registry must be a JSON object")
        return cls(parse_entry(key, value) for key, value in payload.items())

    @classmethod
    def load(cls, path: Path | str) -> "AssetRegistry":
        path = Path(path)
        if not path.is_file():
            return cls.empty()
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"cannot read asset registry {path}: {exc}") from exc
        return cls.from_mapping(payload)

    @classmethod
    def from_rows(cls, rows: Iterable[Mapping[str, Any]]) -> "AssetRegistry":
        """Build from catalogue rows discovered in captured frames."""

        entries: list[AssetInfo] = []
        for row in rows:
            active_id = row.get("active_id")
            name = row.get("name")
            if active_id is None or not name:
                continue
            entries.append(
                AssetInfo(
                    active_id=str(active_id),
                    name=str(name),
                    display_name=str(row.get("display_name", "") or ""),
                    type=str(row.get("type", "") or ""),
                    is_open=_as_bool(row.get("is_open")),
                )
            )
        return cls(entries)

    # -- lookup ------------------------------------------------------------

    def get(self, active_id: Any) -> Optional[AssetInfo]:
        if active_id is None:
            return None
        return self._by_id.get(str(active_id).strip())

    def find(self, name: str) -> Optional[AssetInfo]:
        """Best entry for ``name``. Exact form wins, then the fullest match."""

        if not name:
            return None
        key = str(name).strip()
        best: Optional[AssetInfo] = None
        best_score = 0.0
        for entry in self._entries:
            if normalize_asset_name(entry.name) == normalize_asset_name(key):
                return entry
            score = match_score(entry.name, key)
            if score > best_score:
                best, best_score = entry, score
        if best is not None and best_score >= 1.0:
            return best
        return None

    def id_for(self, name: str) -> Optional[str]:
        entry = self.find(name)
        return entry.active_id if entry else None

    def name_for(self, active_id: Any) -> Optional[str]:
        entry = self.get(active_id)
        return entry.name if entry else None

    def display_name(self, active_id: Any) -> str:
        entry = self.get(active_id)
        return entry.label if entry else ""

    def matches(self, active_id: Any, symbol: str) -> bool:
        """True when the id resolves to ``symbol`` (normalized comparison)."""

        entry = self.get(active_id)
        if entry is None:
            return False
        return names_match(entry.name, symbol)

    # -- serialisation -----------------------------------------------------

    def id_to_name(self) -> dict[str, str]:
        """Legacy shape used by the receiver's labelling."""

        return {key: entry.name for key, entry in sorted(self._by_id.items())}

    def to_mapping(self) -> dict[str, dict[str, Any]]:
        payload: dict[str, dict[str, Any]] = {}
        for key, entry in sorted(self._by_id.items()):
            payload[key] = {
                "name": entry.name,
                "display_name": entry.display_name,
                "type": entry.type,
                "is_open": entry.is_open,
            }
        return payload

    def save(self, path: Path | str) -> Path:
        path = Path(path)
        path.write_text(
            json.dumps(self.to_mapping(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        return path

    # -- dunder ------------------------------------------------------------

    def __len__(self) -> int:
        return len(self._by_id)

    def __bool__(self) -> bool:
        return bool(self._by_id)

    def __iter__(self):
        return iter(sorted(self._by_id.values(), key=lambda entry: entry.name))

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"AssetRegistry(entries={len(self._by_id)})"


def default_registry_path(repo_root: Path) -> Path:
    return Path(repo_root) / DEFAULT_REGISTRY_PATH
