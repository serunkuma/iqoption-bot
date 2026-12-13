"""Find the instrument catalogue in a captured session.

The broker sends a list of instruments shortly after the handshake. Its frame
name and key spellings are not documented, so this module does not assume them:
it looks for a list of objects carrying both an id-like and a name-like key.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence

from engines.market.assets import (
    AssetInfo,
    AssetRegistry,
    match_score,
    name_tokens,
    normalize_asset_name,
)

ID_KEYS = ("active_id", "asset_id", "instrument_id", "id")
NAME_KEYS = ("name", "symbol", "ticker", "instrument", "code")
DISPLAY_KEYS = ("display_name", "displayName", "full_name", "title", "description")

DEFAULT_MIN_ITEMS = 5
MIN_NAME_COVERAGE = 0.8

#: Frame suffixes that carry deltas rather than a full snapshot.
DELTA_SUFFIXES = ("-changed", "-updated", "-delta")


def catalogue_family(frame_name: str) -> str:
    base = str(frame_name)
    for suffix in DELTA_SUFFIXES:
        if base.endswith(suffix):
            base = base[: -len(suffix)]
    return base


def _is_delta(frame_name: str) -> bool:
    return any(str(frame_name).endswith(suffix) for suffix in DELTA_SUFFIXES)


@dataclass(frozen=True)
class Catalogue:
    """A candidate instrument catalogue found in one frame."""

    frame_name: str
    path: str
    id_key: str
    name_key: str
    display_key: Optional[str]
    entries: tuple[AssetInfo, ...]

    @property
    def count(self) -> int:
        return len(self.entries)

    @property
    def family(self) -> str:
        return catalogue_family(self.frame_name)

    def exact_contains(self, symbol: str) -> bool:
        return any(
            normalize_asset_name(entry.name) == normalize_asset_name(symbol)
            for entry in self.entries
        )

    def best_match(self, symbol: str):
        best = None
        best_score = 0.0
        for entry in self.entries:
            score = match_score(entry.name, symbol)
            if score > best_score:
                best, best_score = entry, score
        return best, best_score

    def contains(self, symbol: str) -> bool:
        entry, score = self.best_match(symbol)
        return entry is not None and score >= 1.0

    def id_for(self, symbol: str) -> Optional[str]:
        for entry in self.entries:
            if normalize_asset_name(entry.name) == normalize_asset_name(symbol):
                return entry.active_id
        entry, score = self.best_match(symbol)
        if entry is not None and score >= 1.0:
            return entry.active_id
        return None

    def describe(self) -> str:
        display = self.display_key or "-"
        return (
            f"{self.frame_name:<24} items={self.count:<5} "
            f"id_key={self.id_key:<11} name_key={self.name_key:<9} "
            f"display_key={display:<12} path={self.path}"
        )


def _frame_records(records: Iterable[Mapping[str, Any]]) -> Iterable[dict[str, Any]]:
    for record in records:
        if record.get("kind") != "frame":
            continue
        if record.get("direction") != "in":
            continue
        payload = record.get("payload")
        if not isinstance(payload, str):
            continue
        try:
            parsed = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            yield parsed


def _candidate_lists(payload: Mapping[str, Any]) -> Iterable[tuple[str, Sequence[Any]]]:
    message = payload.get("msg")
    if isinstance(message, list):
        yield "msg", message
    elif isinstance(message, Mapping):
        for key, value in message.items():
            if isinstance(value, list):
                yield f"msg.{key}", value
        body = message.get("body")
        if isinstance(body, Mapping):
            for key, value in body.items():
                if isinstance(value, list):
                    yield f"msg.body.{key}", value
    for key, value in payload.items():
        if isinstance(value, list) and key != "msg":
            yield key, value


def _pick_key(items: Sequence[Mapping[str, Any]], keys: Sequence[str]) -> Optional[str]:
    for key in keys:
        if sum(1 for item in items if key in item) >= max(
            1, int(len(items) * MIN_NAME_COVERAGE)
        ):
            return key
    return None


def _is_name(value: Any) -> bool:
    return isinstance(value, str) and any(char.isalpha() for char in value)


def find_catalogues(
    records: Iterable[Mapping[str, Any]],
    *,
    min_items: int = DEFAULT_MIN_ITEMS,
) -> list[Catalogue]:
    """Return every plausible instrument catalogue, largest first."""

    found: list[Catalogue] = []
    for payload in _frame_records(records):
        frame_name = str(payload.get("name", "<unnamed>"))
        for path, raw in _candidate_lists(payload):
            items = [item for item in raw if isinstance(item, Mapping)]
            required = 1 if _is_delta(frame_name) else min_items
            if len(items) < required:
                continue
            id_key = _pick_key(items, ID_KEYS)
            name_key = _pick_key(items, NAME_KEYS)
            if id_key is None or name_key is None:
                continue

            named = [
                item
                for item in items
                if item.get(id_key) is not None and _is_name(item.get(name_key))
            ]
            if len(named) < required or len(named) < len(items) * MIN_NAME_COVERAGE:
                continue

            display_key = next(
                (key for key in DISPLAY_KEYS if any(key in item for item in named)),
                None,
            )

            entries: dict[str, AssetInfo] = {}
            for item in named:
                active_id = str(item[id_key]).strip()
                if not active_id:
                    continue
                entries[active_id] = AssetInfo(
                    active_id=active_id,
                    name=str(item[name_key]).strip(),
                    display_name=(
                        str(item.get(display_key, "") or "").strip()
                        if display_key
                        else ""
                    ),
                    type=str(item.get("type", "") or "").strip(),
                    is_open=(
                        item.get("is_open")
                        if isinstance(item.get("is_open"), bool)
                        else None
                    ),
                )
            if len(entries) < required:
                continue

            found.append(
                Catalogue(
                    frame_name=frame_name,
                    path=path,
                    id_key=id_key,
                    name_key=name_key,
                    display_key=display_key,
                    entries=tuple(sorted(entries.values(), key=lambda entry: entry.name)),
                )
            )

    found.sort(key=lambda catalogue: catalogue.count, reverse=True)
    return found


@dataclass(frozen=True)
class Selection:
    registry: AssetRegistry
    chosen: Catalogue
    merged_from: tuple[Catalogue, ...]
    exact: bool
    loose: bool

    @property
    def found(self) -> bool:
        return self.exact or self.loose


def merge_catalogues(catalogues: Sequence[Catalogue]) -> AssetRegistry:
    """Merge id→name entries. The first catalogue to define an id wins."""

    merged: dict[str, AssetInfo] = {}
    for catalogue in catalogues:
        for entry in catalogue.entries:
            merged.setdefault(entry.active_id, entry)
    return AssetRegistry(merged.values())


def select_catalogue(
    catalogues: Sequence[Catalogue],
    symbol: str,
    *,
    merge: bool = True,
) -> Selection:
    """Pick the catalogue that can answer for ``symbol``."""

    if not catalogues:
        raise ValueError("no catalogues to select from")

    exact = [item for item in catalogues if item.exact_contains(symbol)]
    loose = [item for item in catalogues if item.contains(symbol)]

    if exact:
        chosen = max(exact, key=lambda item: item.count)
    elif loose:
        chosen = max(loose, key=lambda item: item.count)
    else:
        chosen = max(catalogues, key=lambda item: item.count)

    group: list[Catalogue] = [chosen]
    if merge:
        siblings = [
            item for item in catalogues if item is not chosen and item.family == chosen.family
        ]
        siblings.sort(key=lambda item: item.count, reverse=True)
        group.extend(siblings)

    return Selection(
        registry=merge_catalogues(group),
        chosen=chosen,
        merged_from=tuple(group),
        exact=bool(exact),
        loose=bool(loose) and not exact,
    )


__all__ = [
    "Catalogue",
    "Selection",
    "catalogue_family",
    "find_catalogues",
    "merge_catalogues",
    "select_catalogue",
]
