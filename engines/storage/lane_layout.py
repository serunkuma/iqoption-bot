"""Per-lane storage layout and chronological session consolidation.

Each lane owns its journal/ledger under ``{root}/{source}/{run_id}/lanes/{lane}``
so labels can only resolve against that lane's own ticks. On graceful shutdown
(or via a repair/compact command) the lane files are merged into one
chronological session file at ``{root}/{source}/{run_id}`` -- the same
single-file, time-ordered shape the broker uses for account trades.
"""

from __future__ import annotations

import hashlib
import heapq
import json
import os
import re
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

LANE_STAGING_DIR = "lanes"
SESSION_LAYOUT_VERSION = "session_merged_v1"


def safe_component(value: str) -> str:
    """Return a filesystem-safe path component for a lane symbol."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(value)).strip().rstrip(".")
    return cleaned or "lane"


def run_directory(root: Path | str, source: str, run_id: str) -> Path:
    return Path(root) / str(source) / str(run_id)


def lane_work_directory(
    root: Path | str, source: str, run_id: str, lane: str
) -> Path:
    return (
        run_directory(root, source, run_id)
        / LANE_STAGING_DIR
        / safe_component(lane)
    )


def canonical_file(run_dir: Path | str, filename: str) -> Path:
    return Path(run_dir) / filename


def lane_files(run_dir: Path | str, filename: str) -> List[Tuple[str, Path]]:
    """Return ``(lane, path)`` for staged lane files under ``lanes/``."""
    base = Path(run_dir) / LANE_STAGING_DIR
    if not base.is_dir():
        return []
    found: List[Tuple[str, Path]] = []
    for lane_dir in sorted(path for path in base.iterdir() if path.is_dir()):
        target = lane_dir / filename
        if target.is_file():
            found.append((lane_dir.name, target))
    return found


def has_run_file(run_dir: Path | str, filename: str) -> bool:
    return canonical_file(run_dir, filename).is_file() or bool(
        lane_files(run_dir, filename)
    )


def read_files(run_dir: Path | str, filename: str) -> List[Path]:
    """Files a reader should use: canonical root first, else lane staging."""
    root_file = canonical_file(run_dir, filename)
    if root_file.is_file():
        return [root_file]
    return [path for _lane, path in lane_files(run_dir, filename)]


def read_lane_files(
    run_dir: Path | str, filename: str, lane: Optional[str] = None
) -> List[Path]:
    """Lane-aware files for a specific asset (or all lanes when omitted)."""
    root_file = canonical_file(run_dir, filename)
    staged = lane_files(run_dir, filename)
    if lane is not None:
        wanted = safe_component(lane)
        matching = [path for name, path in staged if name == wanted]
        if matching:
            return matching
        if root_file.is_file():
            return [root_file]
        return []
    if root_file.is_file():
        return [root_file]
    return [path for _name, path in staged]


def file_sha256(path: Path | str) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def iter_jsonl(path: Path | str) -> Iterator[Dict[str, Any]]:
    with Path(path).open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                yield row


def _write_jsonl_rows(path: Path, rows: Iterable[Mapping[str, Any]]) -> Tuple[int, str]:
    digest = hashlib.sha256()
    count = 0
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for row in rows:
            line = json.dumps(dict(row), separators=(",", ":"), default=str) + "\n"
            handle.write(line)
            digest.update(line.encode("utf-8"))
            count += 1
        handle.flush()
        os.fsync(handle.fileno())
    return count, digest.hexdigest()


def _tmp_path(target: Path) -> Path:
    return target.with_name(f".{target.name}.tmp-{os.getpid()}")


def _validate_source_row(
    lane: str, row: Mapping[str, Any], *,
    require_asset: bool = True,
) -> Optional[str]:
    asset = row.get("asset")
    if require_asset and asset is not None and str(asset) != str(lane):
        return (
            f"lane {lane!r} row has asset {asset!r} "
            f"(id={row.get('candidate_id') or row.get('decision_id')})"
        )
    return None


def _sorted_lane_stream(
    lane: str,
    path: Path,
    key_fn: Callable[[Mapping[str, Any]], Any],
    *,
    require_asset: bool,
) -> Iterator[Tuple[Any, int, str, Mapping[str, Any]]]:
    previous_key: Any = None
    for index, row in enumerate(iter_jsonl(path)):
        error = _validate_source_row(lane, row, require_asset=require_asset)
        if error:
            raise ValueError(error)
        key = key_fn(row)
        if previous_key is not None and key < previous_key:
            # Lane writers append in time order, so out-of-order input means
            # the staging file is not safe to stream-merge.
            raise ValueError(
                f"lane file {path} is not chronologically ordered "
                f"at row {index}: {key!r} < {previous_key!r}"
            )
        previous_key = key
        yield (key, 0, lane, row)


def merge_chronological_jsonl(
    run_dir: Path | str,
    *,
    filename: str,
    target_name: str,
    key_fn: Callable[[Mapping[str, Any]], Any],
    require_asset: bool = True,
    metadata: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Stream-merge sorted lane files into one chronological session file.

    Returns merge metadata including source paths/hashes, row count, and target
    hash. Raises on asset mismatch or unsorted input; never overwrites the
    target unless all staging input validated and the temp file was written.
    """
    run_path = Path(run_dir)
    sources = lane_files(run_path, filename)
    if not sources:
        return {
            "merged": False,
            "reason": "no_lane_files",
            "target": str(canonical_file(run_path, target_name)),
            "rows": 0,
            "sources": [],
        }
    streams = []
    source_meta: List[Dict[str, Any]] = []
    for lane, path in sources:
        streams.append(_sorted_lane_stream(lane, path, key_fn, require_asset=require_asset))
        source_meta.append(
            {
                "lane": lane,
                "path": str(path),
                "rows": 0,
                "sha256": file_sha256(path),
            }
        )
    # Merge streams; count rows per lane while writing.
    lane_counts = {lane: 0 for lane, _ in sources}
    unique_sources = []
    for lane, path in sources:
        entry = next(
            item for item in source_meta if item["lane"] == lane and item["path"] == str(path)
        )
        unique_sources.append(entry)
    merged = heapq.merge(*streams, key=lambda item: (item[0], item[2]))

    def _rows() -> Iterator[Mapping[str, Any]]:
        for _key, _idx, lane, row in merged:
            lane_counts[lane] = lane_counts.get(lane, 0) + 1
            yield row

    target = canonical_file(run_path, target_name)
    tmp = _tmp_path(target)
    try:
        count, digest = _write_jsonl_rows(tmp, _rows())
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    for entry in unique_sources:
        entry["rows"] = lane_counts.get(entry["lane"], 0)
        entry["asset"] = entry["lane"]
    payload = {
        "merged": True,
        "target": str(target),
        "rows": count,
        "sha256": digest,
        "sources": unique_sources,
        "merged_at": _now_iso(),
        "layout": SESSION_LAYOUT_VERSION,
    }
    if metadata:
        payload.update(dict(metadata))
    return payload


def merge_label_jsonl(
    run_dir: Path | str,
    *,
    filename: str,
    target_name: str,
    key_fn: Callable[[Mapping[str, Any]], Any],
    require_asset: bool = True,
) -> Dict[str, Any]:
    """Merge small label files and sort them chronologically."""
    run_path = Path(run_dir)
    sources = lane_files(run_path, filename)
    if not sources:
        return {
            "merged": False,
            "reason": "no_lane_files",
            "target": str(canonical_file(run_path, target_name)),
            "rows": 0,
            "sources": [],
        }
    records: List[Tuple[Any, int, Mapping[str, Any]]] = []
    source_meta: List[Dict[str, Any]] = []
    for index, (lane, path) in enumerate(sources):
        source_meta.append(
            {
                "lane": lane,
                "asset": lane,
                "path": str(path),
                "rows": 0,
                "sha256": file_sha256(path),
            }
        )
        for row in iter_jsonl(path):
            error = _validate_source_row(lane, row, require_asset=require_asset)
            if error:
                raise ValueError(error)
            records.append((key_fn(row), index, row))
            source_meta[index]["rows"] += 1
    records.sort(key=lambda item: (item[0], item[1]))
    target = canonical_file(run_path, target_name)
    tmp = _tmp_path(target)
    try:
        count, digest = _write_jsonl_rows(tmp, (row for _key, _idx, row in records))
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return {
        "merged": True,
        "target": str(target),
        "rows": count,
        "sha256": digest,
        "sources": source_meta,
        "merged_at": _now_iso(),
        "layout": SESSION_LAYOUT_VERSION,
    }


def write_json_atomic(path: Path | str, payload: Mapping[str, Any]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = _tmp_path(target)
    try:
        tmp.write_text(
            json.dumps(dict(payload), indent=2, sort_keys=True, default=str) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()



def candidate_row_key(row: Mapping[str, Any]) -> Tuple[Any, ...]:
    return (
        float(row.get("timestamp") or 0.0),
        str(row.get("asset") or ""),
        str(row.get("candidate_id") or ""),
    )


def decision_row_key(row: Mapping[str, Any]) -> Tuple[Any, ...]:
    return (
        float(row.get("timestamp") or 0.0),
        str(row.get("asset") or ""),
        str(row.get("decision_id") or ""),
    )


def candidate_label_key(row: Mapping[str, Any]) -> Tuple[Any, ...]:
    stamp = row.get("label_timestamp")
    if stamp is None:
        stamp = row.get("label_expiry")
    return (
        float(stamp or 0.0),
        str(row.get("asset") or ""),
        int(row.get("expiry") or 0),
        str(row.get("candidate_id") or ""),
    )


def decision_label_key(row: Mapping[str, Any]) -> Tuple[Any, ...]:
    stamp = row.get("label_timestamp")
    if stamp is None:
        stamp = row.get("label_expiry")
    return (
        float(stamp or 0.0),
        str(row.get("asset") or ""),
        str(row.get("decision_id") or ""),
    )


def _lane_metadata_map(run_dir: Path, filename: str) -> Dict[str, Dict[str, Any]]:
    result: Dict[str, Dict[str, Any]] = {}
    for lane, path in lane_files(run_dir, filename):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            payload = {}
        result[lane] = payload if isinstance(payload, dict) else {}
    return result


def consolidate_candidate_ledger(run_dir: Path | str) -> Dict[str, Any]:
    """Merge staged lane candidate ledger + labels into root canonical files."""
    run_path = Path(run_dir)
    staged_candidates = lane_files(run_path, "candidates.jsonl")
    if not staged_candidates:
        return {"merged": False, "reason": "no_lane_files"}
    lane_meta = _lane_metadata_map(run_path, "ledger.json")
    lanes = sorted({lane for lane, _path in staged_candidates})
    candidates_summary = merge_chronological_jsonl(
        run_path,
        filename="candidates.jsonl",
        target_name="candidates.jsonl",
        key_fn=candidate_row_key,
        require_asset=True,
    )
    labels_summary = merge_label_jsonl(
        run_path,
        filename="labels.jsonl",
        target_name="labels.jsonl",
        key_fn=candidate_label_key,
        require_asset=True,
    )
    first_meta = next(iter(lane_meta.values()), {})
    metadata = {
        "ledger_schema_version": max(
            [
                int(meta.get("ledger_schema_version") or 0)
                for meta in lane_meta.values()
            ]
            or [3]
        ),
        "layout": SESSION_LAYOUT_VERSION,
        "source": first_meta.get("source"),
        "run_id": first_meta.get("run_id"),
        "assets": lanes,
        "lanes": lanes,
        "settings_hash": first_meta.get("settings_hash"),
        "feature_schema_version": first_meta.get("feature_schema_version"),
        "feature_schema_versions": {
            lane: lane_meta.get(lane, {}).get("feature_schema_version")
            for lane in lanes
        },
        "context_card_schema_version": first_meta.get(
            "context_card_schema_version"
        ),
        "merged_at": _now_iso(),
        "row_counts": {
            "candidates": candidates_summary.get("rows", 0),
            "labels": labels_summary.get("rows", 0),
        },
        "lane_sources": {
            "candidates": candidates_summary.get("sources"),
            "labels": labels_summary.get("sources"),
        },
        "files": {
            "candidates.jsonl": {
                "rows": candidates_summary.get("rows", 0),
                "sha256": candidates_summary.get("sha256"),
            },
            "labels.jsonl": {
                "rows": labels_summary.get("rows", 0),
                "sha256": labels_summary.get("sha256"),
            },
        },
        "created_at": first_meta.get("created_at"),
    }
    write_json_atomic(run_path / "ledger.json", metadata)
    return {
        "merged": True,
        "directory": str(run_path),
        "lanes": lanes,
        "candidates": candidates_summary,
        "labels": labels_summary,
        "metadata": metadata,
    }


def consolidate_decision_journal(run_dir: Path | str) -> Dict[str, Any]:
    """Merge staged lane decision journal + labels into root canonical files."""
    run_path = Path(run_dir)
    staged_decisions = lane_files(run_path, "decisions.jsonl")
    if not staged_decisions:
        return {"merged": False, "reason": "no_lane_files"}
    lane_meta = _lane_metadata_map(run_path, "journal.json")
    lanes = sorted({lane for lane, _path in staged_decisions})
    decisions_summary = merge_chronological_jsonl(
        run_path,
        filename="decisions.jsonl",
        target_name="decisions.jsonl",
        key_fn=decision_row_key,
        require_asset=True,
    )
    labels_summary = merge_label_jsonl(
        run_path,
        filename="labels.jsonl",
        target_name="labels.jsonl",
        key_fn=decision_label_key,
        require_asset=True,
    )
    first_meta = next(iter(lane_meta.values()), {})
    metadata = {
        "decision_journal_schema_version": first_meta.get(
            "decision_journal_schema_version"
        ),
        "layout": SESSION_LAYOUT_VERSION,
        "source": first_meta.get("source"),
        "run_id": first_meta.get("run_id"),
        "assets": lanes,
        "lanes": lanes,
        "merged_at": _now_iso(),
        "row_counts": {
            "decisions": decisions_summary.get("rows", 0),
            "labels": labels_summary.get("rows", 0),
        },
        "lane_sources": {
            "decisions": decisions_summary.get("sources"),
            "labels": labels_summary.get("sources"),
        },
        "files": {
            "decisions.jsonl": {
                "rows": decisions_summary.get("rows", 0),
                "sha256": decisions_summary.get("sha256"),
            },
            "labels.jsonl": {
                "rows": labels_summary.get("rows", 0),
                "sha256": labels_summary.get("sha256"),
            },
        },
        "created_at": first_meta.get("created_at"),
        "reason_codes": first_meta.get("reason_codes"),
    }
    write_json_atomic(run_path / "journal.json", metadata)
    return {
        "merged": True,
        "directory": str(run_path),
        "lanes": lanes,
        "decisions": decisions_summary,
        "labels": labels_summary,
        "metadata": metadata,
    }


__all__ = [
    "LANE_STAGING_DIR",
    "SESSION_LAYOUT_VERSION",
    "canonical_file",
    "candidate_label_key",
    "candidate_row_key",
    "consolidate_candidate_ledger",
    "consolidate_decision_journal",
    "decision_label_key",
    "decision_row_key",
    "file_sha256",
    "has_run_file",
    "iter_jsonl",
    "lane_files",
    "lane_work_directory",
    "merge_chronological_jsonl",
    "merge_label_jsonl",
    "read_files",
    "read_lane_files",
    "run_directory",
    "safe_component",
    "write_json_atomic",
]
