"""Rebuild historical run labels from the canonical tick store.

Applies to single- and multi-lane runs with tick coverage. If the resolver has
no tick coverage (for example fixture replay runs) and stored labels are
resolved, the run is skipped as ``no_tick_coverage`` and left untouched.
Only labels are rewritten; candidate and decision rows keep their original IDs
and entry data so links to trades, reports and decisions remain intact.
"""

from __future__ import annotations

import bisect
import csv
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from engines.signal.event_driven.contract import EVENT_LABEL_EXPIRIES
from engines.signal.event_driven.ledger import LEDGER_SCHEMA_VERSION
from engines.storage.decisions import DECISION_LABEL_SECONDS
from engines.storage.lane_layout import (
    consolidate_candidate_ledger,
    consolidate_decision_journal,
    candidate_label_key,
    decision_label_key,
    iter_jsonl,
    lane_files,
    write_json_atomic,
)

DEFAULT_MAX_TICK_DELAY_SECONDS = 2.0
REPAIR_SCHEMA_VERSION = "1.0.0"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def _canonical(value: Any) -> str:
    return "".join(ch for ch in str(value or "") if ch.isalnum()).upper()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _utc_day(timestamp: float) -> str:
    return datetime.fromtimestamp(float(timestamp), tz=timezone.utc).strftime(
        "%Y-%m-%d"
    )


def _read_json(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _write_jsonl(path: Path, rows: Iterable[Mapping[str, Any]]) -> Tuple[int, str]:
    digest = hashlib.sha256()
    count = 0
    tmp = path.with_name(f".{path.name}.tmp-{__import__('os').getpid()}")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as handle:
            for row in rows:
                line = json.dumps(dict(row), separators=(",", ":"), default=str) + "\n"
                handle.write(line)
                digest.update(line.encode("utf-8"))
                count += 1
            handle.flush()
            __import__("os").fsync(handle.fileno())
        __import__("os").replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return count, digest.hexdigest()


class TickResolver:
    """Resolve forward prices from data/ticks/{asset}/{UTC-day}.csv."""

    def __init__(
        self,
        tick_root: Path | str,
        *,
        run_root: Optional[Path | str] = None,
        max_tick_delay_seconds: float = DEFAULT_MAX_TICK_DELAY_SECONDS,
    ) -> None:
        self.tick_root = Path(tick_root)
        self.run_root = Path(run_root) if run_root is not None else None
        self.max_delay = float(max_tick_delay_seconds)
        self._day_cache: Dict[Tuple[str, str], Optional[Tuple[List[float], List[float]]]] = {}
        self._run_cache: Dict[Tuple[str, str], Optional[Tuple[List[float], List[float]]]] = {}
        self._asset_dirs: Dict[str, Optional[Path]] = {}
        self._tick_dir_indexed = False

    def _asset_dir(self, asset: str) -> Optional[Path]:
        if asset in self._asset_dirs:
            return self._asset_dirs[asset]
        if not self._tick_dir_indexed:
            self._tick_dir_indexed = True
            if self.tick_root.is_dir():
                for child in self.tick_root.iterdir():
                    if child.is_dir():
                        self._asset_dirs.setdefault(child.name, child)
        direct = self.tick_root / asset
        if direct.is_dir():
            self._asset_dirs[asset] = direct
            return direct
        token = _canonical(asset)
        for name, path in list(self._asset_dirs.items()):
            if _canonical(name) == token:
                self._asset_dirs[asset] = path
                return path
        self._asset_dirs[asset] = None
        return None

    def _load_day(
        self, asset: str, day: str
    ) -> Optional[Tuple[List[float], List[float]]]:
        key = (asset, day)
        if key in self._day_cache:
            return self._day_cache[key]
        directory = self._asset_dir(asset)
        path = directory / f"{day}.csv" if directory is not None else None
        if path is None or not path.is_file():
            self._day_cache[key] = None
            return None
        times: List[float] = []
        prices: List[float] = []
        try:
            with path.open("r", encoding="utf-8", newline="") as handle:
                for row in csv.DictReader(handle):
                    try:
                        stamp = float(row["received_at_ms"]) / 1000.0
                        price = float(row["price"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    if stamp > 0 and price > 0:
                        times.append(stamp)
                        prices.append(price)
        except OSError:
            self._day_cache[key] = None
            return None
        order = sorted(range(len(times)), key=lambda i: times[i])
        times = [times[i] for i in order]
        prices = [prices[i] for i in order]
        result = (times, prices) if times else None
        self._day_cache[key] = result
        return result

    def _load_run_ticks(
        self, asset: str, run_id: str
    ) -> Optional[Tuple[List[float], List[float]]]:
        key = (asset, run_id)
        if key in self._run_cache:
            return self._run_cache[key]
        if self.run_root is None:
            self._run_cache[key] = None
            return None
        path = self.run_root / run_id / "ticks.jsonl"
        if not path.is_file():
            self._run_cache[key] = None
            return None
        times: List[float] = []
        prices: List[float] = []
        token = _canonical(asset)
        for row in iter_jsonl(path):
            if _canonical(row.get("asset")) != token:
                continue
            try:
                stamp = float(row.get("timestamp_ms")) / 1000.0
                price = float(row.get("price"))
            except (TypeError, ValueError):
                continue
            if stamp > 0 and price > 0:
                times.append(stamp)
                prices.append(price)
        order = sorted(range(len(times)), key=lambda i: times[i])
        times = [times[i] for i in order]
        prices = [prices[i] for i in order]
        result = (times, prices) if times else None
        self._run_cache[key] = result
        return result

    def price_at(
        self,
        asset: str,
        deadline: float,
        *,
        run_id: Optional[str] = None,
    ) -> Tuple[Optional[float], Optional[float], str]:
        """Return (price, tick_timestamp, source) for the first tick at/after deadline."""
        deadline = float(deadline)
        day = _utc_day(deadline)
        next_day = (
            datetime.fromtimestamp(deadline, tz=timezone.utc) + timedelta(days=1)
        ).strftime("%Y-%m-%d")
        for source, segments in (
            ("tick_store", [self._load_day(asset, day), self._load_day(asset, next_day)]),
            (
                "run_ticks_journal",
                [self._load_run_ticks(asset, str(run_id))] if run_id else [],
            ),
        ):
            # ``_load_day`` and ``_load_run_ticks`` already cache time-sorted
            # segments; search each segment with bisect instead of re-sorting
            # the combined stream for every label lookup.
            best: Optional[Tuple[float, float]] = None
            for segment in segments:
                if segment is None:
                    continue
                times, prices = segment
                index = bisect.bisect_left(times, deadline)
                if index >= len(times):
                    continue
                stamp = times[index]
                if stamp - deadline > self.max_delay:
                    continue
                candidate = (stamp, prices[index])
                if best is None or candidate[0] < best[0]:
                    best = candidate
            if best is not None:
                return best[1], best[0], source
        return None, None, "missing"


def _iter_rows(paths: Sequence[Path]):
    for path in paths:
        for row in iter_jsonl(path):
            yield row


def _list_labels(paths: Sequence[Path]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for path in paths:
        for row in iter_jsonl(path):
            rows.append(row)
    return rows


def _has_resolved_labels(rows: Iterable[Mapping[str, Any]]) -> bool:
    for row in rows:
        if row.get("missing") or row.get("price") is None:
            continue
        try:
            if float(row.get("price")) > 0:
                return True
        except (TypeError, ValueError):
            continue
    return False


def _row_assets(rows: Iterable[Mapping[str, Any]]) -> List[str]:
    found = set()
    for row in rows:
        asset = row.get("asset")
        if asset:
            found.add(str(asset))
    return sorted(found)


def _run_assets(
    run_dir: Path,
    *,
    meta_name: str,
    row_filename: str,
    run_meta: Optional[Mapping[str, Any]] = None,
) -> List[str]:
    assets = set()
    meta = _read_json(run_dir / meta_name)
    for key in ("assets", "lanes"):
        value = meta.get(key)
        if isinstance(value, list):
            assets.update(str(item) for item in value if str(item or "").strip())
    if run_meta:
        for lane in run_meta.get("lanes") or []:
            if isinstance(lane, Mapping):
                asset = (lane.get("asset") or {}).get("symbol")
                if asset:
                    assets.add(str(asset))
    if not assets:
        files = [run_dir / row_filename] if (run_dir / row_filename).is_file() else []
        files.extend(path for _lane, path in lane_files(run_dir, row_filename))
        for path in files:
            assets.update(_row_assets(iter_jsonl(path)))
    return sorted(assets)


def _rebuild_candidate_labels(
    *,
    candidate_rows: Iterable[Mapping[str, Any]],
    existing_labels: Sequence[Mapping[str, Any]],
    resolver: TickResolver,
    run_id: str,
    max_delay: float = DEFAULT_MAX_TICK_DELAY_SECONDS,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    candidates: Dict[str, Dict[str, Any]] = {}
    for row in candidate_rows:
        cid = str(row.get("candidate_id") or "")
        if not cid:
            continue
        candidates[cid] = {
            "asset": str(row.get("asset") or ""),
            "timestamp": float(row.get("timestamp") or 0.0),
            "entry_price": float(row.get("entry_price") or 0.0),
            "direction_code": row.get("direction_code"),
            "pip_size": float(row.get("pip_size") or 0.0),
        }
    existing_by_candidate: Dict[str, set] = {}
    for row in existing_labels:
        cid = str(row.get("candidate_id") or "")
        expiry = row.get("expiry")
        if cid and expiry is not None:
            existing_by_candidate.setdefault(cid, set()).add(int(expiry))
    expected_expiries = set(int(item) for item in EVENT_LABEL_EXPIRIES) or {
        DECISION_LABEL_SECONDS
    }
    keys: List[Tuple[str, int]] = []
    for cid, info in candidates.items():
        if info["direction_code"] not in (1, -1):
            continue
        expiries = existing_by_candidate.get(cid) or expected_expiries
        for expiry in sorted(expiries):
            keys.append((cid, int(expiry)))
    # Preserve any existing label row whose candidate row is missing from the
    # ledger (should not happen in a normal run); rebuild as missing.
    known = {(cid, exp) for cid, exp in keys}
    for cid, expiries in existing_by_candidate.items():
        for expiry in expiries:
            if (cid, int(expiry)) not in known:
                keys.append((cid, int(expiry)))
                known.add((cid, int(expiry)))
    out: List[Dict[str, Any]] = []
    stats = {"rows": 0, "resolved": 0, "missing": 0, "sources": {}}
    for cid, expiry in keys:
        info = candidates.get(cid)
        row_asset = info["asset"] if info else ""
        if info is None or info["entry_price"] <= 0 or info["timestamp"] <= 0:
            out.append(
                {
                    "candidate_id": cid,
                    "asset": row_asset,
                    "expiry": expiry,
                    "label_expiry": None,
                    "win": None,
                    "missing": True,
                    "repaired": True,
                    "label_source": "missing_candidate",
                }
            )
            stats["missing"] += 1
            stats["rows"] += 1
            continue
        deadline = info["timestamp"] + float(expiry)
        price, tick_ts, source = resolver.price_at(
            info["asset"], deadline, run_id=run_id
        )
        if price is None or tick_ts is None:
            out.append(
                {
                    "candidate_id": cid,
                    "asset": info["asset"],
                    "expiry": expiry,
                    "label_expiry": deadline,
                    "win": None,
                    "missing": True,
                    "repaired": True,
                    "label_source": "missing",
                }
            )
            stats["missing"] += 1
        else:
            delta_price = float(price) - info["entry_price"]
            pip_size = info["pip_size"]
            delta_pips = delta_price / pip_size if pip_size > 0 else 0.0
            win = None
            if info["direction_code"] in (1, -1) and delta_pips != 0.0:
                win = info["direction_code"] * delta_pips > 0
            out.append(
                {
                    "candidate_id": cid,
                    "asset": info["asset"],
                    "expiry": expiry,
                    "label_timestamp": float(tick_ts),
                    "price": float(price),
                    "delta_price": delta_price,
                    "delta_pips": delta_pips,
                    "win": win,
                    "missing": False,
                    "repaired": True,
                    "label_source": source,
                }
            )
            stats["resolved"] += 1
            stats["sources"][source] = stats["sources"].get(source, 0) + 1
        stats["rows"] += 1
    out.sort(key=candidate_label_key)
    return out, stats


def _rebuild_decision_labels(
    *,
    decision_rows: Iterable[Mapping[str, Any]],
    existing_labels: Sequence[Mapping[str, Any]],
    resolver: TickResolver,
    run_id: str,
    max_delay: float = DEFAULT_MAX_TICK_DELAY_SECONDS,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    decisions: Dict[str, Dict[str, Any]] = {}
    for row in decision_rows:
        did = str(row.get("decision_id") or "")
        if not did:
            continue
        decisions[did] = {
            "candidate_id": row.get("candidate_id"),
            "asset": str(row.get("asset") or ""),
            "timestamp": float(row.get("timestamp") or 0.0),
            "entry_price": float(row.get("entry_price") or 0.0),
            "direction_code": row.get("direction_code"),
        }
    existing_expiry: Dict[str, int] = {}
    for row in existing_labels:
        did = str(row.get("decision_id") or "")
        if not did:
            continue
        expiry = row.get("expiry_seconds")
        try:
            existing_expiry[did] = int(expiry) if expiry is not None else DECISION_LABEL_SECONDS
        except (TypeError, ValueError):
            existing_expiry[did] = DECISION_LABEL_SECONDS
        if did not in decisions:
            decisions[did] = {
                "candidate_id": row.get("candidate_id"),
                "asset": str(row.get("asset") or ""),
                "timestamp": 0.0,
                "entry_price": 0.0,
                "direction_code": None,
            }
    out: List[Dict[str, Any]] = []
    stats = {"rows": 0, "resolved": 0, "missing": 0, "draws": 0, "sources": {}}
    for did, info in decisions.items():
        expiry = existing_expiry.get(did, DECISION_LABEL_SECONDS)
        entry_price = info["entry_price"]
        ts = info["timestamp"]
        direction_code = info["direction_code"]
        if direction_code not in (1, -1) or entry_price <= 0 or ts <= 0:
            continue
        deadline = ts + float(expiry)
        price, tick_ts, source = resolver.price_at(
            info["asset"], deadline, run_id=run_id
        )
        if price is None or tick_ts is None:
            out.append(
                {
                    "decision_id": did,
                    "candidate_id": info.get("candidate_id"),
                    "asset": info["asset"],
                    "expiry_seconds": expiry,
                    "label_expiry": deadline,
                    "price": None,
                    "delta_price": None,
                    "win": None,
                    "outcome": None,
                    "missing": True,
                    "repaired": True,
                    "label_source": "missing",
                }
            )
            stats["missing"] += 1
        else:
            delta = float(price) - entry_price
            if abs(delta) <= 1e-12:
                outcome = "draw"
                win = None
                stats["draws"] += 1
            else:
                win = direction_code * delta > 0
                outcome = "win" if win else "loss"
            out.append(
                {
                    "decision_id": did,
                    "candidate_id": info.get("candidate_id"),
                    "asset": info["asset"],
                    "expiry_seconds": expiry,
                    "label_timestamp": float(tick_ts),
                    "label_expiry": deadline,
                    "price": float(price),
                    "delta_price": delta,
                    "win": win,
                    "outcome": outcome,
                    "missing": False,
                    "repaired": True,
                    "label_source": source,
                }
            )
            stats["resolved"] += 1
            stats["sources"][source] = stats["sources"].get(source, 0) + 1
        stats["rows"] += 1
    out.sort(key=decision_label_key)
    return out, stats


def _broker_outcome_map(run_dir: Path) -> Dict[str, str]:
    """Latest settled outcome per candidate id from the run's trades journal."""
    path = run_dir / "trades.jsonl"
    outcomes: Dict[str, str] = {}
    if not path.is_file():
        return outcomes
    for row in iter_jsonl(path):
        outcome = row.get("outcome")
        if outcome not in ("win", "loss", "draw"):
            continue
        ctx = row.get("signal_context") if isinstance(row.get("signal_context"), Mapping) else {}
        candidate_id = row.get("candidate_id") or ctx.get("candidate_id")
        if candidate_id:
            outcomes[str(candidate_id)] = str(outcome)
    return outcomes


def _validate_broker_outcomes(
    rebuilt: Sequence[Mapping[str, Any]],
    run_dir: Path,
) -> Dict[str, Any]:
    broker = _broker_outcome_map(run_dir)
    compared = matched = mismatched = 0
    examples: List[Dict[str, Any]] = []
    for row in rebuilt:
        candidate_id = row.get("candidate_id")
        outcome = row.get("outcome")
        if not candidate_id or outcome not in ("win", "loss", "draw"):
            continue
        expected = broker.get(str(candidate_id))
        if expected is None:
            continue
        compared += 1
        if expected == outcome:
            matched += 1
        else:
            mismatched += 1
            if len(examples) < 10:
                examples.append(
                    {
                        "candidate_id": str(candidate_id),
                        "decision_id": row.get("decision_id"),
                        "broker": expected,
                        "rebuilt": outcome,
                    }
                )
    return {
        "trades_journal": str(run_dir / "trades.jsonl") if (run_dir / "trades.jsonl").is_file() else None,
        "compared": compared,
        "matched": matched,
        "mismatched": mismatched,
        "examples": examples,
    }


def _backup_file(source: Path, backup_root: Path, relative: Path) -> Dict[str, Any]:
    target = backup_root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(source.read_bytes())
    return {
        "source": str(source),
        "backup": str(target),
        "sha256": _sha256(source),
    }


def _apply_labels(
    labels_path: Path,
    rows: Sequence[Mapping[str, Any]],
) -> Tuple[int, str]:
    labels_path.parent.mkdir(parents=True, exist_ok=True)
    return _write_jsonl(labels_path, rows)


def _update_metadata(
    meta_path: Path,
    *,
    defaults: Mapping[str, Any],
    repair: Mapping[str, Any],
) -> None:
    payload = _read_json(meta_path)
    for key, value in defaults.items():
        payload.setdefault(key, value)
    payload["label_repair"] = dict(repair)
    write_json_atomic(meta_path, payload)


def _repair_run_ledger(
    run_dir: Path,
    *,
    mode: str,
    run_id: str,
    resolver: TickResolver,
    run_root: Optional[Path],
    backup_root: Optional[Path],
    apply: bool,
    force: bool,
    max_delay: float,
) -> Dict[str, Any]:
    meta_path = run_dir / "ledger.json"
    meta = _read_json(meta_path)
    run_meta = _read_json(run_root / run_id / "run.json") if run_root else {}
    assets = _run_assets(
        run_dir,
        meta_name="ledger.json",
        row_filename="candidates.jsonl",
        run_meta=run_meta,
    )
    if meta.get("label_repair", {}).get("status") == "applied" and not force:
        return {
            "kind": "ledger",
            "run_id": run_id,
            "mode": mode,
            "skipped": "already_repaired",
            "label_repair": meta.get("label_repair"),
        }
    canonical_candidates = run_dir / "candidates.jsonl"
    canonical_labels = run_dir / "labels.jsonl"
    staged = lane_files(run_dir, "candidates.jsonl")
    if canonical_candidates.is_file():
        candidate_files = [canonical_candidates]
        labels_files = [canonical_labels] if canonical_labels.is_file() else []
        staged_mode = False
    else:
        candidate_files = [path for _lane, path in staged]
        labels_files = [
            path
            for _lane, path in lane_files(run_dir, "labels.jsonl")
        ]
        staged_mode = True
    candidate_rows = _iter_rows(candidate_files)
    existing_labels = _list_labels(labels_files)
    rebuilt, stats = _rebuild_candidate_labels(
        candidate_rows=candidate_rows,
        existing_labels=existing_labels,
        resolver=resolver,
        run_id=run_id,
        max_delay=max_delay,
    )
    result: Dict[str, Any] = {
        "kind": "ledger",
        "run_id": run_id,
        "mode": mode,
        "assets": assets,
        "rows": stats["rows"],
        "resolved": stats["resolved"],
        "missing": stats["missing"],
        "sources": stats["sources"],
        "applied": False,
        "staged": staged_mode,
    }
    if stats["resolved"] == 0 and _has_resolved_labels(existing_labels):
        result["skipped"] = "no_tick_coverage"
        return result
    if not apply:
        return result
    repair_meta = {
        "status": "applied",
        "repaired_at": _now_iso(),
        "source": "tick_store",
        "assets": assets,
        "rows": stats["rows"],
        "resolved": stats["resolved"],
        "missing": stats["missing"],
        "sources": stats["sources"],
        "backups": [],
    }
    if staged_mode:
        # Rebuild each staged lane file independently, then merge canonical.
        for lane, _path in staged:
            lane_candidates = _iter_rows([run_dir / "lanes" / lane / "candidates.jsonl"])
            lane_labels_path = run_dir / "lanes" / lane / "labels.jsonl"
            lane_existing = (
                _list_labels([lane_labels_path]) if lane_labels_path.is_file() else []
            )
            lane_rows, lane_stats = _rebuild_candidate_labels(
                candidate_rows=lane_candidates,
                existing_labels=lane_existing,
                resolver=resolver,
                run_id=run_id,
                max_delay=max_delay,
            )
            if backup_root is not None and lane_labels_path.is_file():
                repair_meta["backups"].append(
                    _backup_file(
                        lane_labels_path,
                        backup_root,
                        Path("event_ledger") / mode / run_id / "lanes" / lane / "labels.jsonl",
                    )
                )
            _apply_labels(lane_labels_path, lane_rows)
        consolidated = consolidate_candidate_ledger(run_dir)
        result["consolidated"] = consolidated
        meta_path = run_dir / "ledger.json"
    else:
        if backup_root is not None and canonical_labels.is_file():
            repair_meta["backups"].append(
                _backup_file(
                    canonical_labels,
                    backup_root,
                    Path("event_ledger") / mode / run_id / "labels.jsonl",
                )
            )
        _apply_labels(canonical_labels, rebuilt)
    repair_meta["labels_sha256"] = _sha256(canonical_labels)
    _update_metadata(
        meta_path,
        defaults={
            "ledger_schema_version": LEDGER_SCHEMA_VERSION,
            "source": mode,
            "run_id": run_id,
            "assets": assets,
        },
        repair=repair_meta,
    )
    result["applied"] = True
    result["label_repair"] = repair_meta
    return result


def _repair_run_decisions(
    run_dir: Path,
    *,
    mode: str,
    run_id: str,
    resolver: TickResolver,
    run_root: Optional[Path],
    backup_root: Optional[Path],
    apply: bool,
    force: bool,
    max_delay: float,
) -> Dict[str, Any]:
    meta_path = run_dir / "journal.json"
    meta = _read_json(meta_path)
    run_meta = _read_json(run_root / run_id / "run.json") if run_root else {}
    assets = _run_assets(
        run_dir,
        meta_name="journal.json",
        row_filename="decisions.jsonl",
        run_meta=run_meta,
    )
    if meta.get("label_repair", {}).get("status") == "applied" and not force:
        return {
            "kind": "decisions",
            "run_id": run_id,
            "mode": mode,
            "skipped": "already_repaired",
            "label_repair": meta.get("label_repair"),
        }
    canonical_decisions = run_dir / "decisions.jsonl"
    canonical_labels = run_dir / "labels.jsonl"
    staged = lane_files(run_dir, "decisions.jsonl")
    if canonical_decisions.is_file():
        decision_files = [canonical_decisions]
        labels_files = [canonical_labels] if canonical_labels.is_file() else []
        staged_mode = False
    else:
        decision_files = [path for _lane, path in staged]
        labels_files = [
            path for _lane, path in lane_files(run_dir, "labels.jsonl")
        ]
        staged_mode = True
    decision_rows = _iter_rows(decision_files)
    existing_labels = _list_labels(labels_files)
    rebuilt, stats = _rebuild_decision_labels(
        decision_rows=decision_rows,
        existing_labels=existing_labels,
        resolver=resolver,
        run_id=run_id,
        max_delay=max_delay,
    )
    broker_check = _validate_broker_outcomes(
        rebuilt, run_root / run_id if run_root is not None else run_dir
    )
    result: Dict[str, Any] = {
        "kind": "decisions",
        "run_id": run_id,
        "mode": mode,
        "assets": assets,
        "rows": stats["rows"],
        "resolved": stats["resolved"],
        "missing": stats["missing"],
        "draws": stats["draws"],
        "sources": stats["sources"],
        "broker_check": broker_check,
        "applied": False,
        "staged": staged_mode,
    }
    if stats["resolved"] == 0 and _has_resolved_labels(existing_labels):
        result["skipped"] = "no_tick_coverage"
        return result
    if not apply:
        return result
    repair_meta = {
        "status": "applied",
        "repaired_at": _now_iso(),
        "source": "tick_store",
        "assets": assets,
        "rows": stats["rows"],
        "resolved": stats["resolved"],
        "missing": stats["missing"],
        "draws": stats["draws"],
        "sources": stats["sources"],
        "broker_check": broker_check,
        "backups": [],
    }
    if staged_mode:
        for lane, _path in staged:
            lane_decisions = _iter_rows(
                [run_dir / "lanes" / lane / "decisions.jsonl"]
            )
            lane_labels_path = run_dir / "lanes" / lane / "labels.jsonl"
            lane_existing = (
                _list_labels([lane_labels_path]) if lane_labels_path.is_file() else []
            )
            lane_rows, _lane_stats = _rebuild_decision_labels(
                decision_rows=lane_decisions,
                existing_labels=lane_existing,
                resolver=resolver,
                run_id=run_id,
                max_delay=max_delay,
            )
            if backup_root is not None and lane_labels_path.is_file():
                repair_meta["backups"].append(
                    _backup_file(
                        lane_labels_path,
                        backup_root,
                        Path("decisions") / mode / run_id / "lanes" / lane / "labels.jsonl",
                    )
                )
            _apply_labels(lane_labels_path, lane_rows)
        consolidated = consolidate_decision_journal(run_dir)
        result["consolidated"] = consolidated
        meta_path = run_dir / "journal.json"
    else:
        if backup_root is not None and canonical_labels.is_file():
            repair_meta["backups"].append(
                _backup_file(
                    canonical_labels,
                    backup_root,
                    Path("decisions") / mode / run_id / "labels.jsonl",
                )
            )
        _apply_labels(canonical_labels, rebuilt)
    repair_meta["labels_sha256"] = _sha256(canonical_labels)
    _update_metadata(
        meta_path,
        defaults={
            "decision_journal_schema_version": "1.1.0",
            "source": mode,
            "run_id": run_id,
            "assets": assets,
        },
        repair=repair_meta,
    )
    result["applied"] = True
    result["label_repair"] = repair_meta
    return result


def repair_all(
    *,
    ledger_root: Path | str,
    decision_root: Path | str,
    tick_root: Path | str,
    run_root: Optional[Path | str] = None,
    backup_root: Optional[Path | str] = None,
    report_root: Optional[Path | str] = None,
    apply: bool = False,
    force: bool = False,
    run_id: Optional[str] = None,
    mode: Optional[str] = None,
    max_tick_delay_seconds: float = DEFAULT_MAX_TICK_DELAY_SECONDS,
) -> Dict[str, Any]:
    ledger_root = Path(ledger_root)
    decision_root = Path(decision_root)
    tick_root = Path(tick_root)
    run_root_path = Path(run_root) if run_root is not None else None
    stamp = _stamp()
    backup_dir = (
        Path(backup_root)
        if backup_root is not None
        else Path(ledger_root).parent / "backups" / "label_repair" / stamp
    )
    resolver = TickResolver(
        tick_root,
        run_root=run_root_path,
        max_tick_delay_seconds=max_tick_delay_seconds,
    )
    results: List[Dict[str, Any]] = []
    for kind, root in (("ledger", ledger_root), ("decisions", decision_root)):
        if not root.is_dir():
            continue
        modes = [mode] if mode else sorted(path.name for path in root.iterdir() if path.is_dir())
        for mode_name in modes:
            mode_dir = root / mode_name
            if not mode_dir.is_dir():
                continue
            for run_dir in sorted(path for path in mode_dir.iterdir() if path.is_dir()):
                rid = run_dir.name
                if run_id and rid != run_id:
                    continue
                if kind == "ledger":
                    result = _repair_run_ledger(
                        run_dir,
                        mode=mode_name,
                        run_id=rid,
                        resolver=resolver,
                        run_root=run_root_path,
                        backup_root=backup_dir if apply else None,
                        apply=apply,
                        force=force,
                        max_delay=max_tick_delay_seconds,
                    )
                else:
                    result = _repair_run_decisions(
                        run_dir,
                        mode=mode_name,
                        run_id=rid,
                        resolver=resolver,
                        run_root=run_root_path,
                        backup_root=backup_dir if apply else None,
                        apply=apply,
                        force=force,
                        max_delay=max_tick_delay_seconds,
                    )
                results.append(result)
    summary = {
        "schema_version": REPAIR_SCHEMA_VERSION,
        "generated_at": _now_iso(),
        "apply": bool(apply),
        "backup_root": str(backup_dir) if apply else None,
        "max_tick_delay_seconds": float(max_tick_delay_seconds),
        "runs": results,
        "totals": {
            "runs_seen": len(results),
            "runs_applied": sum(1 for item in results if item.get("applied")),
            "rows": sum(int(item.get("rows") or 0) for item in results),
            "resolved": sum(int(item.get("resolved") or 0) for item in results),
            "missing": sum(int(item.get("missing") or 0) for item in results),
            "draws": sum(int(item.get("draws") or 0) for item in results),
        },
    }
    if apply:
        report_dir = (
            Path(report_root)
            if report_root is not None
            else Path(ledger_root).parent / "analysis" / "label_repair"
        )
        report_dir.mkdir(parents=True, exist_ok=True)
        report_path = report_dir / f"{stamp}_label_repair.json"
        write_json_atomic(report_path, summary)
        summary["report_path"] = str(report_path)
    return summary


def summarize_text(summary: Mapping[str, Any]) -> str:
    lines = [
        f"label repair ({'apply' if summary.get('apply') else 'dry-run'})",
        f"runs={summary['totals']['runs_seen']} applied={summary['totals']['runs_applied']} "
        f"rows={summary['totals']['rows']} resolved={summary['totals']['resolved']} "
        f"missing={summary['totals']['missing']} draws={summary['totals']['draws']}",
    ]
    for item in summary.get("runs", []):
        status = (
            f"SKIPPED({item['skipped']})"
            if item.get("skipped")
            else ("APPLIED" if item.get("applied") else "DRY-RUN")
        )
        lines.append(
            f"  {item['kind']:<9} {item['mode']}/{item['run_id']} {status} "
            f"assets={len(item.get('assets') or [])} rows={item.get('rows')} "
            f"resolved={item.get('resolved')} missing={item.get('missing')}"
        )
    if summary.get("backup_root"):
        lines.append(f"backups: {summary['backup_root']}")
    if summary.get("report_path"):
        lines.append(f"report : {summary['report_path']}")
    return "\n".join(lines)


__all__ = [
    "REPAIR_SCHEMA_VERSION",
    "TickResolver",
    "repair_all",
    "summarize_text",
]
