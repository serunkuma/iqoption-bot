"""Turn a captured scroll session into candles and derived ticks.

The page requests history itself when you scroll. This module pairs each
``get-candles`` request with its response by ``request_id`` (the broker echoes
it), reads the bar size from the request, and stores the result.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from .catalogue import find_catalogues, select_catalogue
from engines.market.assets import names_match
from .models import Candle, HarvestReport, derive_ticks
from .storage import (
    candles_path,
    coverage,
    derived_path,
    write_candles,
    write_derived,
)

#: Request frame names that ask the broker for bars.
HISTORY_REQUESTS = ("get-candles", "get-first-candles")

DEFAULT_SYMBOL = "BCHUSD_otc"

#: Request ids we send start high so they cannot collide with the page's own.
REQUEST_ID_BASE = 900_000


def build_candle_request(
    *,
    active_id: str | int,
    size: int,
    from_id: int,
    to_id: int,
    request_id: int,
    local_time: int = 0,
) -> dict:
    """Build the same ``get-candles`` frame the chart sends when scrolling."""

    return {
        "name": "sendMessage",
        "request_id": str(request_id),
        "local_time": int(local_time),
        "msg": {
            "name": "get-candles",
            "version": "2.0",
            "body": {
                "active_id": int(active_id),
                "size": int(size),
                "from_id": int(from_id),
                "to_id": int(to_id),
                "split_normalization": True,
                "only_closed": True,
            },
        },
    }


def _live_anchors(
    records: Iterable[Mapping[str, Any]],
) -> dict[tuple[str, int], list[tuple[int, int]]]:
    """Latest candle ids seen in live chart frames, per ``(active_id, size)``.

    ``candle-generated`` carries one subscribed size; ``candles-generated``
    carries a map of every size for the chart. They give a valid anchor even
    when no history response has arrived in this capture yet.
    """

    anchors: dict[tuple[str, int], list[tuple[int, int]]] = {}
    for record in records:
        if record.get("kind") != "frame" or record.get("direction") != "in":
            continue
        data = _parse_frame(record)
        if data is None:
            continue
        name = data.get("name")
        if name not in ("candle-generated", "candles-generated"):
            continue
        message = data.get("msg")
        if not isinstance(message, Mapping):
            continue
        active_id = message.get("active_id")
        if active_id is None:
            continue
        if name == "candle-generated":
            raw_items: list[Mapping[str, Any]] = [message]
        else:
            nested = message.get("candles")
            if not isinstance(nested, Mapping):
                continue
            raw_items = []
            for size_key, raw in nested.items():
                if not isinstance(raw, Mapping):
                    continue
                raw_items.append({"size": size_key, **raw})
        for raw in raw_items:
            try:
                size = int(raw["size"])
                candle_id = int(raw["id"])
                start = int(raw["from"])
            except (KeyError, TypeError, ValueError):
                continue
            anchors.setdefault((str(active_id), size), []).append(
                (candle_id, start)
            )
    return anchors


def _registry_active_id(symbol: str) -> Optional[str]:
    """Resolve ``symbol`` through the repo asset registry when no catalogue arrived."""

    try:
        from engines.market.assets import AssetRegistry, default_registry_path

        root = Path(__file__).resolve().parents[2]
        entry = AssetRegistry.load(default_registry_path(root)).find(symbol)
    except Exception:
        return None
    return str(entry.active_id) if entry is not None else None


def latest_state(path: Path | str, symbol: str) -> Optional[dict]:
    """Oldest and newest candle id for ``symbol`` in a capture."""

    parsed = parse_capture(path)
    name_by_id, _ = resolve_names(parsed.records, symbol)
    registry_id = _registry_active_id(symbol)

    def matches(active_id: str, name: Optional[str]) -> bool:
        if registry_id is not None:
            return str(active_id) == registry_id
        if name is not None:
            return names_match(name, symbol)
        return False

    best: Optional[dict] = None
    for (active_id, size), candles in parsed.candles.items():
        name = name_by_id.get(active_id)
        if not matches(active_id, name):
            continue
        ids = [candle.candle_id for candle in candles if candle.candle_id]
        numeric = []
        for value in ids:
            try:
                numeric.append(int(value))
            except (TypeError, ValueError):
                continue
        if not numeric:
            continue
        candidate = {
            "asset": name or f"asset_{active_id}",
            "active_id": active_id,
            "size": size,
            "oldest_id": min(numeric),
            "newest_id": max(numeric),
            "oldest_start": min(candle.start for candle in candles),
            "candles": len(candles),
        }
        if best is None or candidate["candles"] > best["candles"]:
            best = candidate
    if best is not None:
        return best

    # No history response yet: fall back to the latest live chart candle so a
    # backfill can start without reloading the page.
    live = _live_anchors(parsed.records)
    candidates: list[tuple[tuple[int, int, int], dict]] = []
    for (active_id, size), points in live.items():
        name = name_by_id.get(active_id)
        if not matches(active_id, name):
            continue
        if not points:
            continue
        newest_id = max(candle_id for candle_id, _start in points)
        earliest_start = min(start for _candle_id, start in points)
        candidate = {
            "asset": name or f"asset_{active_id}",
            "active_id": active_id,
            "size": size,
            # The latest live bar may still be forming; page from it inclusive.
            "oldest_id": newest_id + 1,
            "newest_id": newest_id,
            "oldest_start": earliest_start,
            "candles": 0,
            "source": "live",
        }
        # Prefer the 5s chart when the broker streams every size for an asset.
        rank = (0 if size == 5 else 1, abs(size - 5), -len(points))
        candidates.append((rank, candidate))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    return candidates[0][1]


def response_summary(
    path: Path | str, request_id: int, *, tail_bytes: Optional[int] = None
) -> Optional[dict]:
    """Describe the response to one of our own requests, if it arrived."""

    wanted = str(request_id)
    for record in _read_records(path, tail_bytes=tail_bytes):
        if record.get("kind") != "frame" or record.get("direction") != "in":
            continue
        data = _parse_frame(record)
        if data is None or data.get("name") != "candles":
            continue
        if str(data.get("request_id")) != wanted:
            continue
        message = data.get("msg")
        candles = message.get("candles") if isinstance(message, Mapping) else None
        if not isinstance(candles, list) or not candles:
            return {"count": 0, "first": None, "last": None}
        starts = []
        ids = []
        for raw in candles:
            if not isinstance(raw, Mapping):
                continue
            try:
                starts.append(int(raw["from"]))
            except (KeyError, TypeError, ValueError):
                pass
            try:
                ids.append(int(raw["id"]))
            except (KeyError, TypeError, ValueError):
                pass
        return {
            "count": len(candles),
            "first": min(starts) if starts else None,
            "last": max(starts) if starts else None,
            "min_id": min(ids) if ids else None,
            "max_id": max(ids) if ids else None,
        }
    return None


@dataclass
class _Request:
    active_id: str
    size: Optional[int]


@dataclass
class _Parsed:
    frames: int = 0
    requests: int = 0
    responses: int = 0
    candles: dict[tuple[str, int], list[Candle]] = field(default_factory=dict)
    records: list[Mapping[str, Any]] = field(default_factory=list)


def _read_records(
    path: Path, *, tail_bytes: Optional[int] = None
) -> list[Mapping[str, Any]]:
    records: list[Mapping[str, Any]] = []
    if tail_bytes is not None:
        try:
            with Path(path).open("rb") as handle:
                handle.seek(0, 2)
                size = handle.tell()
                start = max(0, size - int(tail_bytes))
                handle.seek(start)
                raw_data = handle.read()
        except OSError:
            return records
        raw_lines = raw_data.splitlines()
        if start > 0 and raw_lines:
            # The first slice can be a partial line; the rest are complete.
            raw_lines = raw_lines[1:]
        lines: Iterable[str] = (
            raw.decode("utf-8", errors="ignore") for raw in raw_lines
        )
    else:
        with Path(path).open("r", encoding="utf-8") as handle:
            lines = list(handle)
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _parse_frame(record: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    payload = record.get("payload")
    if not isinstance(payload, str):
        return None
    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _request_meta(data: Mapping[str, Any]) -> Optional[_Request]:
    message = data.get("msg")
    if not isinstance(message, Mapping):
        return None
    name = str(message.get("name", ""))
    if name not in HISTORY_REQUESTS:
        return None
    body = message.get("body")
    if not isinstance(body, Mapping):
        return None
    active_id = body.get("active_id")
    if active_id is None:
        return None
    raw_size = body.get("size")
    try:
        size = int(raw_size) if raw_size is not None else None
    except (TypeError, ValueError):
        size = None
    return _Request(active_id=str(active_id), size=size)


def _candle_from(raw: Mapping[str, Any], *, active_id: str, size: int) -> Optional[Candle]:
    try:
        start = int(raw["from"])
        end = int(raw["to"])
        return Candle(
            asset=active_id,
            size=size,
            start=start,
            end=end,
            open=float(raw["open"]),
            high=float(raw["max"]),
            low=float(raw["min"]),
            close=float(raw["close"]),
            volume=float(raw.get("volume") or 0.0),
            candle_id=str(raw.get("id")) if raw.get("id") is not None else None,
        )
    except (KeyError, TypeError, ValueError):
        return None


def parse_capture(path: Path | str, *, now: Optional[int] = None) -> _Parsed:
    """Extract every completed candle from a capture session."""

    current = int(now if now is not None else time.time())
    parsed = _Parsed(records=_read_records(path))
    pending: dict[str, _Request] = {}

    for record in parsed.records:
        if record.get("kind") != "frame":
            continue
        parsed.frames += 1
        data = _parse_frame(record)
        if data is None:
            continue
        direction = record.get("direction")

        if direction == "out":
            meta = _request_meta(data)
            if meta is not None:
                request_id = data.get("request_id")
                if request_id is not None:
                    pending[str(request_id)] = meta
                parsed.requests += 1
            continue

        if direction != "in" or data.get("name") != "candles":
            continue
        request_id = data.get("request_id")
        meta = pending.get(str(request_id)) if request_id is not None else None
        if meta is None:
            continue
        message = data.get("msg")
        raw_candles = message.get("candles") if isinstance(message, Mapping) else None
        if not isinstance(raw_candles, list) or not raw_candles:
            continue

        parsed.responses += 1
        for raw in raw_candles:
            if not isinstance(raw, Mapping):
                continue
            size = meta.size
            if size is None:
                try:
                    size = int(raw["to"]) - int(raw["from"])
                except (KeyError, TypeError, ValueError):
                    continue
            if size <= 0:
                continue
            candle = _candle_from(raw, active_id=meta.active_id, size=size)
            if candle is None:
                continue
            if candle.end > current:
                # The forming bar is incomplete; never store it.
                continue
            parsed.candles.setdefault((meta.active_id, size), []).append(candle)

    return parsed


def resolve_names(
    records: Iterable[Mapping[str, Any]],
    symbol: str,
) -> tuple[dict[str, str], int]:
    """Map ``active_id`` → name from the capture's catalogues.

    Returns ``(name_by_id, registry_entries)``.
    """

    catalogues = find_catalogues(records)
    if not catalogues:
        return {}, 0

    selection = select_catalogue(catalogues, symbol)
    name_by_id: dict[str, str] = {}
    families = {selection.chosen.family}
    for catalogue in catalogues:
        if catalogue.family in families:
            for entry in catalogue.entries:
                name_by_id.setdefault(entry.active_id, entry.name)
    for catalogue in catalogues:
        if catalogue.family in families:
            continue
        for entry in catalogue.entries:
            name_by_id.setdefault(entry.active_id, entry.name)
    return name_by_id, len(selection.registry)


def _validate_rollup(candles: dict[tuple[str, int], list[Candle]]) -> Optional[str]:
    """Compare 12 × 5s aggregated bars against the broker's own 60s bars."""

    assets = {asset for asset, _size in candles}
    notes: list[str] = []
    for asset in sorted(assets):
        fine = candles.get((asset, 5))
        coarse = candles.get((asset, 60))
        if not fine or not coarse:
            continue
        buckets: dict[int, list[Candle]] = {}
        for candle in fine:
            buckets.setdefault(candle.start - candle.start % 60, []).append(candle)
        reference = {candle.start: candle for candle in coarse}
        matched = 0
        compared = 0
        for bucket, bars in buckets.items():
            target = reference.get(bucket)
            if target is None or len(bars) != 12:
                continue
            bars.sort(key=lambda candle: candle.start)
            compared += 1
            if (
                abs(bars[0].open - target.open) < 1e-9
                and abs(max(bar.high for bar in bars) - target.high) < 1e-9
                and abs(min(bar.low for bar in bars) - target.low) < 1e-9
                and abs(bars[-1].close - target.close) < 1e-9
            ):
                matched += 1
        if compared:
            notes.append(f"{asset} 5s->60s {matched}/{compared} exact")
    return "; ".join(notes) if notes else None


def harvest_session(
    path: Path | str,
    root: Path | str,
    *,
    symbol: str = DEFAULT_SYMBOL,
    derive: bool = True,
    validate: bool = True,
    window: Optional[tuple[int, int]] = None,
    now: Optional[int] = None,
    fallback_name: Optional[str] = None,
) -> HarvestReport:
    """Parse a capture, write candles, and derive ticks.

    ``window`` filters which bars are stored. It is additive: bars already on
    disk are never removed.
    """

    path = Path(path)
    report = HarvestReport(session=path.parent.name)
    if window is not None:
        report.window_start, report.window_end = window
    parsed = parse_capture(path, now=now)
    report.frames = parsed.frames
    report.requests = parsed.requests
    report.responses = parsed.responses

    if not parsed.candles:
        if parsed.requests == 0:
            report.warnings.append(
                "no history requests were captured. Set the chart timeframe and "
                "scroll left while harvest is listening, then press Ctrl+C."
            )
        else:
            report.warnings.append(
                f"{parsed.requests} history requests but no completed candles. "
                "Wait for the chart to finish loading before pressing Ctrl+C."
            )
        return report

    name_by_id, registry_entries = resolve_names(parsed.records, symbol)
    if fallback_name:
        # A live daemon capture starts after the tabs loaded, so the page's
        # one-time instrument catalogue is usually absent. Fall back to the
        # generated asset registry for the requested symbol instead of writing
        # history under an opaque ``asset_<active_id>`` folder.
        try:
            from engines.market.assets import (
                AssetRegistry,
                default_registry_path,
            )

            registry = AssetRegistry.load(
                default_registry_path(Path(__file__).resolve().parents[2])
            )
        except Exception:
            registry = None
        if registry is not None:
            for active_id, _size in parsed.candles:
                if active_id in name_by_id:
                    continue
                entry = registry.get(active_id)
                if entry is not None and names_match(entry.name, fallback_name):
                    name_by_id[active_id] = entry.name
    report.registry_entries = registry_entries

    keep_active_ids: Optional[set[str]] = None
    if fallback_name:
        keep_active_ids = {
            active_id
            for active_id, _size in parsed.candles
            if name_by_id.get(active_id) is not None
            and (
                name_by_id[active_id] == fallback_name
                or names_match(name_by_id[active_id], fallback_name)
            )
        }

    grouped: dict[tuple[str, int], list[Candle]] = {}
    for (active_id, size), candles in parsed.candles.items():
        if keep_active_ids is not None and active_id not in keep_active_ids:
            continue
        asset = name_by_id.get(active_id, f"asset_{active_id}")
        renamed = [
            Candle(
                asset=asset,
                size=candle.size,
                start=candle.start,
                end=candle.end,
                open=candle.open,
                high=candle.high,
                low=candle.low,
                close=candle.close,
                volume=candle.volume,
                candle_id=candle.candle_id,
                provenance=candle.provenance,
            )
            for candle in candles
            if window is None or window[0] <= candle.start < window[1]
        ]
        if renamed:
            grouped.setdefault((asset, size), []).extend(renamed)

    if not grouped:
        report.warnings.append(
            "no bars fell inside the requested window; scroll further back or "
            "widen --from/--to"
        )
        return report

    # Overlapping scroll windows repeat the same bars; keep one per (start, size).
    for key, candles in list(grouped.items()):
        unique = {(candle.start, candle.size): candle for candle in candles}
        grouped[key] = list(unique.values())

    for (asset, size), candles in sorted(grouped.items()):
        target = candles_path(root, asset, size)
        written, _stored_total = write_candles(target, candles)
        report.written.append(str(written))
        report.added += len(candles)
        # Report what is on disk, not just what this run added.
        stored = coverage(root, asset, size)
        if stored is None:
            count, first, last = len(candles), min(c.start for c in candles), max(
                c.start for c in candles
            )
        else:
            count, first, last = stored
        report.assets.setdefault(asset, {})[size] = (count, first, last)
        report.candles += count

    if derive:
        for asset in sorted({asset for asset, _size in grouped}):
            ticks = [
                tick
                for (group_asset, _size), candles in grouped.items()
                if group_asset == asset
                for candle in candles
                for tick in derive_ticks(candle)
            ]
            target = derived_path(root, asset)
            written, total = write_derived(target, ticks)
            report.derived += len(ticks)
            report.written.append(f"{written} ({total} rows)")

    if validate:
        report.validation = _validate_rollup(grouped)

    if grouped:
        starts = [
            first
            for by_size in report.assets.values()
            for _count, first, _last in by_size.values()
        ]
        ends = [
            last
            for by_size in report.assets.values()
            for _count, _first, last in by_size.values()
        ]
        report.captured_first = min(starts) if starts else None
        report.captured_last = max(ends) if ends else None
        if (
            report.window_start is not None
            and report.captured_first is not None
            and report.captured_first > report.window_start + 60
        ):
            report.warnings.append(
                "stored data does not reach the requested start; "
                "the oldest bar is later than --from"
            )

    return report
