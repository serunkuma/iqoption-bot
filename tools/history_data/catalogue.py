"""Build the asset registry from a captured instrument catalogue.

The broker sends a catalogue of instruments right after the handshake. Its frame
name and key spellings are not documented, so this module does not assume them:
it scans captured frames for a list of objects that carry both an id-like key and
a name-like key, and reports the candidates it found.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence

from engines.market.assets import AssetInfo, AssetRegistry

ID_KEYS = ("active_id", "asset_id", "instrument_id", "id")
NAME_KEYS = ("name", "symbol", "ticker", "instrument", "code")
DISPLAY_KEYS = ("display_name", "displayName", "full_name", "title", "description")

DEFAULT_MIN_ITEMS = 5
MIN_NAME_COVERAGE = 0.8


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
    """Yield ``(path, list)`` candidates one level below the envelope."""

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
        if sum(1 for item in items if key in item) >= max(1, int(len(items) * MIN_NAME_COVERAGE)):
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
            if len(items) < min_items:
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
            if len(named) < min_items or len(named) < len(items) * MIN_NAME_COVERAGE:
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
            if len(entries) < min_items:
                continue

            found.append(
                Catalogue(
                    frame_name=frame_name,
                    path=path,
                    id_key=id_key,
                    name_key=name_key,
                    display_key=display_key,
                    entries=tuple(sorted(entries.values(), key=lambda e: e.name)),
                )
            )

    found.sort(key=lambda catalogue: catalogue.count, reverse=True)
    return found


def best_catalogue(catalogues: Sequence[Catalogue]) -> Optional[Catalogue]:
    return catalogues[0] if catalogues else None


def registry_from(catalogue: Catalogue) -> AssetRegistry:
    return AssetRegistry(catalogue.entries)


def write_registry(registry: AssetRegistry, path: Path | str) -> Path:
    return registry.save(path)


def pin_active_id(settings_path: Path | str, registry: AssetRegistry, symbol: str) -> Optional[str]:
    """Write ``asset.active_id`` for ``symbol``. Returns the new id or ``None``."""

    resolved = registry.id_for(symbol)
    if resolved is None:
        return None

    path = Path(settings_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    asset = payload.setdefault("asset", {})
    asset["active_id"] = int(resolved) if str(resolved).isdigit() else resolved
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return resolved
