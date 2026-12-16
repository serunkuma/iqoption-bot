"""Playbook creation tool: inventory, scan, profile, walk, draft, scorecard, validate, freeze.

Versioned bundles are written under ``config/playbooks/{version}/`` and never
overwritten.  Discovery caches and audit reports live under
``data/playbooks/{version}/``.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from engines.signal.event_driven.calibration import EventDrivenCalibration
from engines.signal.event_driven.context_card import (
    CONTEXT_CARD_SCHEMA_VERSION,
    ContextCardPolicy,
)
from engines.signal.event_driven.playbook import (
    AXIS_DEFINITIONS,
    AXIS_FEATURE_NAMES,
    AXIS_IDS,
    AXIS_MAX,
    BREAKEVEN,
    DEFAULT_PAYOUT,
    PLAYBOOK_SCHEMA_VERSION,
    SCORECARD_SCHEMA_VERSION,
    TOTAL_MAX_SCORE,
    axis_feature_vector,
    calibrate_axis_thresholds,
    match_playbook,
    match_playbook_dna,
    raw_axis_value,
    score_row,
)
from engines.signal.event_driven.playbook_scan import scan_tick_files
from engines.signal.event_driven.replay import read_capture_csv
from settings import SettingsError, load_settings
from tools.playbook.templates import (
    ASSET_HISTORY_FOLDER,
    ASSETS,
    GATE_CONFIG,
    GLOBAL_VETOES,
    PLAYBOOK_ID,
    PLAYBOOK_VERSION_DEFAULT,
    TOOL_VERSION,
    date_ranges,
    playbook_templates,
    split_for,
)

ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# basic file / json helpers


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + f".tmp-{os.getpid()}")
    temp.write_text(
        json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n",
        encoding="utf-8",
    )
    os.replace(temp, path)


def _update_json_locked(path: Path, mutator) -> Any:
    """Read-modify-write JSON under a small cross-process lock file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    deadline = time.time() + 120.0
    handle = None
    while time.time() < deadline:
        try:
            handle = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            time.sleep(0.1)
    if handle is None:
        raise TimeoutError(f"could not acquire lock for {path}")
    try:
        os.close(handle)
        payload = _read_json(path) if path.is_file() else {}
        result = mutator(payload)
        if result is not None:
            payload = result
        _write_json(path, payload)
        return payload
    finally:
        try:
            lock_path.unlink()
        except OSError:
            pass


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _paths(version: str) -> Dict[str, Path]:
    data_root = ROOT / "data" / "playbooks" / version
    config_root = ROOT / "config" / "playbooks" / version
    return {
        "data": data_root,
        "discovery": data_root / "discovery",
        "config": config_root,
        "scan_manifest": data_root / "scan_manifest.json",
        "inventory": ROOT / "data" / "playbooks" / "inventory.json",
        "profile_md": data_root / "profile.md",
        "profile_json": data_root / "profile.json",
        "walk": data_root / "review_packets",
        "draft_playbook": data_root / "draft_playbook.json",
        "draft_scorecard": data_root / "draft_scorecard.json",
        "validated_playbook": data_root / "validated_playbook.json",
        "validated_scorecard": data_root / "validated_scorecard.json",
        "validation_json": data_root / "validation.json",
        "validation_md": data_root / "validation.md",
        "report_json": data_root / "report.json",
        "report_md": data_root / "report.md",
    }


def _settings():
    return load_settings("settings.json", repo_root=ROOT)


def _asset_schedules(settings) -> Dict[str, Any]:
    schedules: Dict[str, Any] = {}
    for lane in settings.lanes:
        if lane.asset.schedule is not None:
            schedules[lane.symbol] = lane.asset.schedule
    return schedules


def _calibration():
    return EventDrivenCalibration.load(str(ROOT / "config" / "event_driven.manual.json"))


def _tick_ranges(path: Path) -> Dict[str, Any]:
    rows = 0
    first: Optional[float] = None
    last: Optional[float] = None
    provenance_counts: Counter[str] = Counter()
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        columns = list(reader.fieldnames or [])
        ts_col = (
            "received_at_ms"
            if "received_at_ms" in columns
            else "epoch_ns"
            if "epoch_ns" in columns
            else "timestamp_ns"
            if "timestamp_ns" in columns
            else None
        )
        divisor = 1_000_000_000.0 if ts_col in ("epoch_ns", "timestamp_ns") else 1000.0
        for row in reader:
            rows += 1
            provenance_counts[str(row.get("provenance") or "unknown")] += 1
            try:
                stamp = float(row.get(ts_col)) / divisor if ts_col else None
            except (TypeError, ValueError):
                stamp = None
            if stamp is not None:
                if first is None or stamp < first:
                    first = stamp
                if last is None or stamp > last:
                    last = stamp
    return {
        "path": str(path),
        "rows": rows,
        "columns": columns,
        "sha256": _sha256(path),
        "size_bytes": path.stat().st_size,
        "first_timestamp": first,
        "last_timestamp": last,
        "first_utc": _iso(first),
        "last_utc": _iso(last),
        "provenance": dict(sorted(provenance_counts.items())),
    }


def _iso(timestamp: Optional[float]) -> Optional[str]:
    if timestamp is None:
        return None
    return datetime.fromtimestamp(float(timestamp), tz=timezone.utc).isoformat()


def _read_parquet(path: Path):
    import pandas as pd

    return pd.read_parquet(path)


def _write_parquet(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    import pandas as pd

    path.parent.mkdir(parents=True, exist_ok=True)
    frame = pd.DataFrame(list(rows))
    frame.to_parquet(path, index=False, compression="zstd")


def _load_discovery(version: str, *, assets: Optional[Sequence[str]] = None):
    import pandas as pd

    paths = _paths(version)
    files = sorted(paths["discovery"].glob("*.parquet"))
    if assets:
        wanted = {str(asset) for asset in assets}
        files = [path for path in files if path.stem in wanted]
    if not files:
        raise ValueError(
            f"no discovery parquet found under {paths['discovery']}; run scan first"
        )
    frames = [_read_parquet(path) for path in files]
    return pd.concat(frames, ignore_index=True, sort=False)


def _rows_for_split(frame, split: str) -> List[Dict[str, Any]]:
    if "split" not in frame.columns:
        return []
    subset = frame[frame["split"] == split]
    return subset.to_dict("records")


def _labelled_stats(rows: Sequence[Mapping[str, Any]], *, payout: float = DEFAULT_PAYOUT) -> Dict[str, Any]:
    n = len(rows)
    wins = sum(1 for row in rows if row.get("outcome") == "win")
    losses = sum(1 for row in rows if row.get("outcome") == "loss")
    draws = sum(1 for row in rows if row.get("outcome") == "draw")
    decided = wins + losses
    win_rate = (wins / decided) if decided else None
    ev = (
        (win_rate * payout - (1.0 - win_rate))
        if win_rate is not None
        else None
    )
    low, high = _wilson(wins, decided)
    by_asset: Dict[str, Dict[str, Any]] = {}
    by_day: Counter[str] = Counter()
    for row in rows:
        asset = str(row.get("asset") or "unknown")
        day = str(row.get("day") or "unknown")
        by_day[day] += 1
        bucket = by_asset.setdefault(
            asset,
            {"n": 0, "wins": 0, "losses": 0, "draws": 0, "net": 0.0},
        )
        bucket["n"] += 1
        outcome = row.get("outcome")
        if outcome == "win":
            bucket["wins"] += 1
            bucket["net"] += payout
        elif outcome == "loss":
            bucket["losses"] += 1
            bucket["net"] -= 1.0
        elif outcome == "draw":
            bucket["draws"] += 1
    for bucket in by_asset.values():
        decided_asset = bucket["wins"] + bucket["losses"]
        bucket["win_rate"] = (
            bucket["wins"] / decided_asset if decided_asset else None
        )
        bucket["ev"] = bucket["net"] / bucket["n"] if bucket["n"] else None
        bucket["nonnegative"] = bool(bucket["n"] and bucket["net"] >= 0)
    max_share = (
        max((bucket["n"] for bucket in by_asset.values()), default=0) / n
        if n
        else 0.0
    )
    return {
        "n": n,
        "wins": wins,
        "losses": losses,
        "draws": draws,
        "decided": decided,
        "win_rate": win_rate,
        "wilson_low": low,
        "wilson_high": high,
        "ev": ev,
        "payout": payout,
        "net_at_1": (wins * payout - losses),
        "assets": dict(sorted(by_asset.items())),
        "days": dict(sorted(by_day.items())),
        "distinct_days": len({day for day in by_day if day and day != "unknown"}),
        "max_asset_share": max_share,
    }


def _wilson(wins: int, n: int, z: float = 1.96) -> Tuple[Optional[float], Optional[float]]:
    if n <= 0:
        return None, None
    p = wins / n
    denominator = 1.0 + z * z / n
    center = (p + z * z / (2.0 * n)) / denominator
    margin = (
        z * math.sqrt((p * (1.0 - p) + z * z / (4.0 * n)) / n) / denominator
    )
    return max(0.0, center - margin), min(1.0, center + margin)


# ---------------------------------------------------------------------------
# commands


def cmd_inventory(args: argparse.Namespace) -> int:
    paths = _paths(args.version)
    settings = _settings()
    assets = list(ASSETS)
    manifest: Dict[str, Any] = {
        "tool_version": TOOL_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "assets": {},
    }
    for asset in assets:
        folder = ASSET_HISTORY_FOLDER[asset]
        synthetic = ROOT / "data" / "history" / "assets" / folder / "synthetic-5s-ticks.csv"
        live_files = sorted((ROOT / "data" / "ticks" / asset).glob("*.csv"))
        asset_entry: Dict[str, Any] = {
            "history_folder": folder,
            "synthetic_ticks": _tick_ranges(synthetic) if synthetic.is_file() else None,
            "live_ticks": [_tick_ranges(path) for path in live_files],
            "discovery_dates_utc": list(_discovery_range(asset)),
            "holdout_dates_utc": list(_holdout_range(asset)),
            "schedule": (
                settings.lanes[0].asset.schedule is not None if settings.lanes else False
            ),
        }
        schedules = _asset_schedules(settings)
        asset_entry["has_schedule"] = asset in schedules
        manifest["assets"][asset] = asset_entry
    manifest["splits"] = date_ranges()
    _write_json(paths["inventory"], manifest)
    print(f"inventory written: {paths['inventory']}")
    for asset, entry in manifest["assets"].items():
        synth = entry.get("synthetic_ticks") or {}
        live = entry.get("live_ticks") or []
        print(
            f"  {asset}: synthetic_rows={synth.get('rows', 0)} "
            f"live_files={len(live)} live_rows={sum(item.get('rows', 0) for item in live)}"
        )
    return 0


def _discovery_range(asset: str) -> Tuple[str, str]:
    from tools.playbook.templates import DISCOVERY_DATES

    return DISCOVERY_DATES[asset]


def _holdout_range(asset: str) -> Tuple[str, str]:
    from tools.playbook.templates import HOLDOUT_DATES

    return HOLDOUT_DATES[asset]


def _v4_dataset_counts(asset: str) -> Dict[str, int]:
    base = ROOT / "data" / "event_datasets" / asset / "v4_path"
    result: Dict[str, int] = {}
    if not base.is_dir():
        return result
    for name in (
        "train_dec07_10.jsonl",
        "train_dec08_11.jsonl",
        "holdout_dec11.jsonl",
        "holdout_dec14.jsonl",
    ):
        path = base / name
        if path.is_file():
            with path.open("r", encoding="utf-8") as handle:
                result[name] = sum(1 for line in handle if line.strip())
    return result


def cmd_scan(args: argparse.Namespace) -> int:
    paths = _paths(args.version)
    existing = sorted(paths["discovery"].glob("*.parquet")) if paths["discovery"].is_dir() else []
    if existing and not args.force:
        raise SystemExit(
            f"discovery cache already exists under {paths['discovery']}; pass --force to rescan"
        )
    settings = _settings()
    schedules = _asset_schedules(settings)
    calibration = _calibration()
    assets = [asset for asset in ASSETS if not args.assets or asset in set(args.assets)]
    paths["discovery"].mkdir(parents=True, exist_ok=True)
    scan_manifest: Dict[str, Any] = {
        "tool_version": TOOL_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "context_card_schema_version": CONTEXT_CARD_SCHEMA_VERSION,
        "assets": {},
        "splits": date_ranges(),
        "drift_check": {},
    }
    policy = ContextCardPolicy()
    for asset in assets:
        folder = ASSET_HISTORY_FOLDER[asset]
        pip_size = calibration.pip_size(asset)
        min_tick = calibration.min_tick_size(asset)
        schedule = schedules.get(asset)
        asset_rows: List[Dict[str, Any]] = []
        asset_stats: Dict[str, Any] = {}

        synthetic = ROOT / "data" / "history" / "assets" / folder / "synthetic-5s-ticks.csv"
        if synthetic.is_file():
            file_rows: List[Dict[str, Any]] = []

            def _emit_synthetic(row: Dict[str, Any]) -> None:
                split = split_for(asset, "synthetic_5s", str(row.get("day")))
                if split is None:
                    return
                row["split"] = split
                file_rows.append(row)

            stats = scan_tick_files(
                asset,
                [synthetic],
                pip_size=pip_size,
                min_tick_size=min_tick,
                provenance="synthetic_5s",
                split="auto",
                schedule=schedule,
                policy=policy,
                on_row=_emit_synthetic,
            )
            split_counts = Counter(row["split"] for row in file_rows)
            asset_stats["synthetic_5s"] = {
                "file": str(synthetic),
                "sha256": _sha256(synthetic),
                "stats": {
                    "ticks_read": stats.ticks_read,
                    "events_found": stats.events_found,
                    "candidates_found": stats.candidates_found,
                    "candidates_emitted": stats.candidates_emitted,
                    "missing_labels": stats.missing_labels,
                    "families": stats.families,
                },
                "split_counts": dict(sorted(split_counts.items())),
                "rows_kept": len(file_rows),
            }
            asset_rows.extend(file_rows)

        live_files = sorted((ROOT / "data" / "ticks" / asset).glob("*.csv"))
        if live_files:
            live_rows: List[Dict[str, Any]] = []

            def _emit_live(row: Dict[str, Any]) -> None:
                split = split_for(asset, "live", str(row.get("day")))
                if split is None:
                    return
                row["split"] = split
                live_rows.append(row)

            stats = scan_tick_files(
                asset,
                live_files,
                pip_size=pip_size,
                min_tick_size=min_tick,
                provenance="live",
                split="live_validation",
                schedule=schedule,
                policy=policy,
                on_row=_emit_live,
            )
            asset_stats["live"] = {
                "files": [str(path) for path in live_files],
                "sha256": {str(path): _sha256(path) for path in live_files},
                "stats": {
                    "ticks_read": stats.ticks_read,
                    "events_found": stats.events_found,
                    "candidates_found": stats.candidates_found,
                    "candidates_emitted": stats.candidates_emitted,
                    "missing_labels": stats.missing_labels,
                    "families": stats.families,
                },
                "split_counts": dict(
                    sorted(Counter(row["split"] for row in live_rows).items())
                ),
                "rows_kept": len(live_rows),
            }
            asset_rows.extend(live_rows)

        if not asset_rows:
            print(f"  {asset}: no rows")
            scan_manifest["assets"][asset] = asset_stats
            continue
        output = paths["discovery"] / f"{asset}.parquet"
        _write_parquet(output, asset_rows)
        asset_stats["parquet"] = str(output)
        asset_stats["parquet_sha256"] = _sha256(output)
        asset_stats["row_count"] = len(asset_rows)
        scan_manifest["assets"][asset] = asset_stats
        existing_counts = _v4_dataset_counts(asset)
        drift_entry = {
            "scan_events_found": {
                source: entry["stats"]["events_found"]
                for source, entry in asset_stats.items()
                if isinstance(entry, dict) and "stats" in entry
            },
            "scan_candidates_emitted": sum(
                entry["stats"]["candidates_emitted"]
                for entry in asset_stats.values()
                if isinstance(entry, dict) and "stats" in entry
            ),
            "existing_v4_event_rows": existing_counts,
        }
        scan_manifest["drift_check"][asset] = drift_entry

        def _merge_manifest(existing: Dict[str, Any]) -> Dict[str, Any]:
            existing.setdefault("tool_version", TOOL_VERSION)
            existing.setdefault("created_at", scan_manifest["created_at"])
            existing["context_card_schema_version"] = CONTEXT_CARD_SCHEMA_VERSION
            existing.setdefault("splits", date_ranges())
            existing.setdefault("assets", {})[asset] = asset_stats
            existing.setdefault("drift_check", {})[asset] = drift_entry
            return existing

        _update_json_locked(paths["scan_manifest"], _merge_manifest)
        print(
            f"  {asset}: rows={len(asset_rows)} "
            f"splits={dict(Counter(row['split'] for row in asset_rows))} "
            f"parquet={output}"
        )
    print(f"scan manifest written: {paths['scan_manifest']}")
    return 0


def cmd_profile(args: argparse.Namespace) -> int:
    paths = _paths(args.version)
    frame = _load_discovery(args.version, assets=args.assets)
    rows = frame.to_dict("records")
    family_summary: Dict[str, Dict[str, Any]] = {}
    by_family: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in rows:
        family = f"{row.get('event_id')}:{row.get('reading')}"
        by_family[family].append(row)

    def _stats_dict(subset: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
        stats = _labelled_stats(subset)
        return {
            "n": stats["n"],
            "wins": stats["wins"],
            "losses": stats["losses"],
            "draws": stats["draws"],
            "win_rate": stats["win_rate"],
            "ev": stats["ev"],
            "wilson_low": stats["wilson_low"],
            "assets": {
                asset: {
                    "n": bucket["n"],
                    "win_rate": bucket["win_rate"],
                    "ev": bucket["ev"],
                }
                for asset, bucket in stats["assets"].items()
            },
        }

    for family, subset in sorted(by_family.items()):
        entry = {
            "all": _stats_dict(subset),
            "by_split": {},
            "by_asset": {},
            "by_asset_split": {},
            "by_direction": {},
            "by_trigger": {},
            "by_auction_state": {},
            "by_structure": {},
            "by_volatility": {},
            "by_walk_against": {},
            "by_session_phase": {},
        }
        for split in ("discovery", "holdout", "live_validation"):
            split_rows = [row for row in subset if row.get("split") == split]
            entry["by_split"][split] = _stats_dict(split_rows)
        for asset in sorted({str(row.get("asset")) for row in subset}):
            asset_rows = [row for row in subset if str(row.get("asset")) == asset]
            entry["by_asset"][asset] = _stats_dict(asset_rows)
            entry["by_asset_split"][asset] = {
                split: _stats_dict(
                    [row for row in asset_rows if row.get("split") == split]
                )
                for split in ("discovery", "holdout", "live_validation")
            }
        for label, field in (
            ("direction", "direction"),
            ("trigger", "trigger_level"),
            ("auction_state", "auction_state.label"),
            ("structure", "structure.short_term"),
            ("volatility", "volatility.state"),
            ("walk_against", "tick_walk_180s.against_side"),
            ("session_phase", "session.phase"),
        ):
            buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
            for row in subset:
                buckets[str(row.get(field))].append(row)
            entry[f"by_{label}"] = {
                key: _stats_dict(value) for key, value in sorted(buckets.items())
            }
        family_summary[family] = entry

    payload = {
        "version": args.version,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "row_count": len(rows),
        "families": family_summary,
    }
    _write_json(paths["profile_json"], payload)
    lines = [
        f"# Playbook discovery profile — {args.version}",
        "",
        f"Rows: {len(rows)}",
        "",
        "| Family | Split | N | Wins | Losses | Draws | Win% | EV |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for family, entry in family_summary.items():
        for split in ("discovery", "holdout", "live_validation"):
            stats = entry["by_split"].get(split) or {}
            if not stats.get("n"):
                continue
            rate = stats.get("win_rate")
            ev = stats.get("ev")
            lines.append(
                f"| {family} | {split} | {stats['n']} | {stats['wins']} | "
                f"{stats['losses']} | {stats['draws']} | "
                f"{'n/a' if rate is None else f'{rate*100:.1f}%'} | "
                f"{'n/a' if ev is None else f'{ev:+.4f}'} |"
            )
    lines.extend(["", "## Family detail (discovery)", ""])
    for family, entry in family_summary.items():
        stats = entry["by_split"].get("discovery") or {}
        lines.append(f"### {family}")
        lines.append("")
        lines.append(
            f"- discovery n={stats.get('n')} win_rate={_fmt_pct(stats.get('win_rate'))} "
            f"ev={_fmt_num(stats.get('ev'))}"
        )
        for label in (
            "direction",
            "trigger",
            "auction_state",
            "structure",
            "volatility",
            "walk_against",
            "session_phase",
        ):
            bucket = entry.get(f"by_{label}") or {}
            top = sorted(
                bucket.items(),
                key=lambda item: -(item[1].get("n") or 0),
            )[:8]
            lines.append(
                f"- {label}: "
                + ", ".join(
                    f"{key}(n={value.get('n')},wr={_fmt_pct(value.get('win_rate'))},ev={_fmt_num(value.get('ev'))})"
                    for key, value in top
                )
            )
        lines.append("")
    paths["profile_md"].parent.mkdir(parents=True, exist_ok=True)
    paths["profile_md"].write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"profile written: {paths['profile_md']} / {paths['profile_json']}")
    return 0


def _fmt_pct(value: Optional[float]) -> str:
    return "n/a" if value is None else f"{float(value)*100:.2f}%"


def _fmt_num(value: Optional[float], digits: int = 4) -> str:
    return "n/a" if value is None else f"{float(value):+.{digits}f}"


def cmd_draft(args: argparse.Namespace) -> int:
    paths = _paths(args.version)
    frame = _load_discovery(args.version, assets=args.assets)
    discovery_rows = _rows_for_split(frame, "discovery")
    playbooks = playbook_templates()
    for playbook in playbooks:
        matched = [
            row
            for row in discovery_rows
            if match_playbook_dna(row, playbook)
            and match_playbook(row, playbook, global_vetoes=GLOBAL_VETOES)[0]
        ]
        playbook["status"] = "watch"
        playbook["confidence"] = "low"
        playbook["evidence"] = {
            "discovery": _labelled_stats(matched),
        }
    payload = {
        "schema_version": PLAYBOOK_SCHEMA_VERSION,
        "playbook_id": PLAYBOOK_ID,
        "version": args.version,
        "status": "draft",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "tool_version": TOOL_VERSION,
        "asset_scope": list(ASSETS),
        "payout_rate": DEFAULT_PAYOUT,
        "breakeven": BREAKEVEN,
        "context_card_schema_version": CONTEXT_CARD_SCHEMA_VERSION,
        "policy_version": "1",
        "provenance": {
            "discovery": ["synthetic_5s"],
            "validation_synthetic": ["synthetic_5s"],
            "validation_live": ["live"],
            "splits": date_ranges(),
            "corpus_manifest": str(paths["inventory"]),
        },
        "global_vetoes": GLOBAL_VETOES,
        "gates": GATE_CONFIG,
        "playbooks": playbooks,
        "excluded": [],
    }
    _write_json(paths["draft_playbook"], payload)
    print(f"draft playbook written: {paths['draft_playbook']}")
    for playbook in playbooks:
        n = (playbook["evidence"]["discovery"] or {}).get("n")
        print(f"  {playbook['id']}: discovery matched n={n}")
    return 0


def _fit_axis_model(
    rows: Sequence[Mapping[str, Any]],
    axis_id: str,
) -> Optional[Dict[str, Any]]:
    if len(rows) < 30:
        return None
    decided = [row for row in rows if row.get("outcome") in ("win", "loss")]
    if len(decided) < 30:
        return None
    y = [1 if row.get("outcome") == "win" else 0 for row in decided]
    if len(set(y)) < 2:
        return None
    feature_names = list(AXIS_FEATURE_NAMES.get(axis_id, ()))
    if not feature_names:
        return None
    vectors = [axis_feature_vector(row, axis_id) for row in decided]
    means: List[float] = []
    scales: List[float] = []
    columns: List[List[float]] = []
    for name in feature_names:
        raw = [vector.get(name) for vector in vectors]
        present = [float(value) for value in raw if value is not None]
        mean = sum(present) / len(present) if present else 0.0
        variance = (
            sum((value - mean) ** 2 for value in present) / len(present)
            if present
            else 0.0
        )
        scale = math.sqrt(variance) if variance > 0 else 1.0
        means.append(mean)
        scales.append(scale)
        columns.append(
            [
                (0.0 if value is None else (float(value) - mean) / scale)
                for value in raw
            ]
        )
    try:
        import numpy as np
        from sklearn.linear_model import LogisticRegression

        matrix = np.asarray(columns, dtype=float).T
        model = LogisticRegression(C=0.3, max_iter=1000, solver="lbfgs")
        model.fit(matrix, np.asarray(y, dtype=int))
        coefficients = [float(value) for value in model.coef_[0]]
        intercept = float(model.intercept_[0])
    except Exception:
        return None
    return {
        "type": "logistic",
        "feature_names": feature_names,
        "coefficients": [round(value, 8) for value in coefficients],
        "intercept": round(intercept, 8),
        "means": [round(value, 8) for value in means],
        "scales": [round(value, 8) for value in scales],
        "fit_rows": len(decided),
        "calibrated_on": "discovery",
    }


def cmd_calibrate_scorecard(args: argparse.Namespace) -> int:
    paths = _paths(args.version)
    playbook_payload = _read_json(paths["draft_playbook"])
    frame = _load_discovery(args.version, assets=args.assets)
    discovery_rows = _rows_for_split(frame, "discovery")
    profiles: Dict[str, Any] = {}
    for playbook in playbook_payload["playbooks"]:
        matched = [
            row
            for row in discovery_rows
            if match_playbook_dna(row, playbook)
            and match_playbook(row, playbook, global_vetoes=GLOBAL_VETOES)[0]
        ]
        decided = [row for row in matched if row.get("outcome") in ("win", "loss")]
        wins = sum(1 for row in decided if row.get("outcome") == "win")
        # Bayesian shrinkage toward 0.5 with 5 pseudo-observations.
        probability = (wins + 2.5) / (len(decided) + 5.0) if decided else 0.5
        probability = max(0.01, min(0.99, probability))
        empirical_stats = _labelled_stats(matched)
        axis_models: Dict[str, Any] = {}
        for axis in AXIS_DEFINITIONS:
            axis_id = str(axis["id"])
            model = _fit_axis_model(matched, axis_id)
            if model is not None:
                axis_models[axis_id] = model
        profile: Dict[str, Any] = {
            "probability_estimate": round(float(probability), 6),
            "probability_source": (
                "calibrated_risk_axis_model"
                if "risk_expectancy" in axis_models
                else "discovery_empirical"
            ),
            "empirical": empirical_stats,
            "axis_models": axis_models,
            "axis_thresholds": {},
            "recommended_min_total": 0,
            "recommended_axis_minimums": {},
            "calibrated_on": "discovery",
            "calibration_n": len(matched),
        }
        axis_thresholds: Dict[str, List[float]] = {}
        for axis in AXIS_DEFINITIONS:
            axis_id = str(axis["id"])
            values = [raw_axis_value(axis_id, row, profile)[0] for row in matched]
            if axis_id == "risk_expectancy":
                axis_thresholds[axis_id] = [
                    round(BREAKEVEN, 6),
                    round(BREAKEVEN + 0.03, 6),
                ]
            else:
                axis_thresholds[axis_id] = calibrate_axis_thresholds(
                    values, int(axis["max_score"])
                )
        profile["axis_thresholds"] = axis_thresholds
        # Calibrate total cutoff on discovery matched rows.
        scored = []
        for row in matched:
            score = score_row(
                row,
                str(playbook["id"]),
                {"axes": list(AXIS_DEFINITIONS), "playbook_profiles": {str(playbook["id"]): profile}},
                global_vetoes=GLOBAL_VETOES,
                playbook_vetoes=playbook.get("vetoes") or (),
            )
            outcome = row.get("outcome")
            if outcome in ("win", "loss", "draw"):
                scored.append((score["total_score"], outcome))
        best = None
        for minimum in range(0, TOTAL_MAX_SCORE + 1):
            selected = [outcome for score, outcome in scored if score >= minimum]
            decisive = [outcome for outcome in selected if outcome in ("win", "loss")]
            if len(selected) < int(GATE_CONFIG["scorecard_min_selected"]):
                continue
            if len(matched) and len(selected) / len(matched) < float(GATE_CONFIG["scorecard_min_coverage"]):
                continue
            if not decisive:
                continue
            wins_sel = sum(1 for outcome in decisive if outcome == "win")
            win_rate = wins_sel / len(decisive)
            ev = win_rate * DEFAULT_PAYOUT - (1.0 - win_rate)
            key = (ev, win_rate, len(selected))
            if best is None or key > best[0]:
                best = (key, minimum, {
                    "selected_n": len(selected),
                    "decided": len(decisive),
                    "win_rate": win_rate,
                    "ev": ev,
                    "coverage": len(selected) / len(matched) if matched else 0.0,
                })
        if best is None:
            profile["recommended_min_total"] = 0
            profile["calibration_selection"] = None
        else:
            profile["recommended_min_total"] = int(best[1])
            profile["calibration_selection"] = best[2]
        profiles[str(playbook["id"])] = profile
    scorecard = {
        "schema_version": SCORECARD_SCHEMA_VERSION,
        "scorecard_id": "iq-manual-scorecard",
        "version": args.version,
        "playbook_id": playbook_payload["playbook_id"],
        "playbook_version": args.version,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "payout_rate": DEFAULT_PAYOUT,
        "breakeven": BREAKEVEN,
        "total_max_score": TOTAL_MAX_SCORE,
        "axes": [dict(axis) for axis in AXIS_DEFINITIONS],
        "playbook_profiles": profiles,
        "notes": (
            "Generated from discovery replay data. The matcher may copy/tune "
            "this scorecard independently of the frozen playbook."
        ),
    }
    _write_json(paths["draft_scorecard"], scorecard)
    print(f"draft scorecard written: {paths['draft_scorecard']}")
    for playbook in playbook_payload["playbooks"]:
        profile = profiles[str(playbook["id"])]
        print(
            f"  {playbook['id']}: n={profile['calibration_n']} "
            f"p={profile['probability_estimate']:.4f} "
            f"min_total={profile['recommended_min_total']}"
        )
    return 0


def _matched_split(rows: Sequence[Mapping[str, Any]], playbook: Mapping[str, Any]) -> List[Dict[str, Any]]:
    matched = []
    for row in rows:
        if not match_playbook_dna(row, playbook):
            continue
        ok, _, _ = match_playbook(row, playbook, global_vetoes=GLOBAL_VETOES)
        if ok:
            matched.append(dict(row))
    return matched


def _score_selected(
    rows: Sequence[Mapping[str, Any]],
    playbook: Mapping[str, Any],
    scorecard: Mapping[str, Any],
) -> List[Dict[str, Any]]:
    selected = []
    for row in rows:
        result = score_row(
            row,
            str(playbook["id"]),
            scorecard,
            global_vetoes=GLOBAL_VETOES,
            playbook_vetoes=playbook.get("vetoes") or (),
        )
        if result["passed"]:
            selected.append(row)
    return selected


def _simulate_holdout(
    rows: Sequence[Mapping[str, Any]],
    playbook: Mapping[str, Any],
    scorecard: Mapping[str, Any],
) -> Dict[str, Any]:
    by_asset: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in rows:
        if not match_playbook_dna(row, playbook):
            continue
        ok, _, _ = match_playbook(row, playbook, global_vetoes=GLOBAL_VETOES)
        if not ok:
            continue
        result = score_row(
            row,
            str(playbook["id"]),
            scorecard,
            global_vetoes=GLOBAL_VETOES,
            playbook_vetoes=playbook.get("vetoes") or (),
        )
        if result["passed"]:
            by_asset[str(row.get("asset"))].append(row)
    placed: List[Dict[str, Any]] = []
    for asset, asset_rows in by_asset.items():
        last_entry: Optional[float] = None
        for row in sorted(asset_rows, key=lambda item: float(item.get("timestamp") or 0.0)):
            stamp = float(row.get("timestamp") or 0.0)
            if last_entry is not None and stamp - last_entry < 60.0:
                continue
            last_entry = stamp
            placed.append(row)
    return _labelled_stats(placed)


def _gates_for_playbook(
    study: Mapping[str, Mapping[str, Any]],
    live: Mapping[str, Any],
) -> Tuple[str, str, List[str]]:
    missed: List[str] = []
    discovery = study.get("discovery") or {}
    holdout = study.get("holdout") or {}
    if discovery.get("n", 0) < int(GATE_CONFIG["discovery_min_pooled"]):
        missed.append("discovery_min_pooled")
    assets_ok = sum(
        1 for bucket in (discovery.get("assets") or {}).values()
        if bucket.get("n", 0) >= int(GATE_CONFIG["discovery_min_per_asset"])
    )
    if assets_ok < int(GATE_CONFIG["discovery_min_assets"]):
        missed.append("discovery_min_assets")
    if (discovery.get("win_rate") or 0.0) < float(GATE_CONFIG["discovery_min_win_rate"]):
        missed.append("discovery_min_win_rate")
    if (discovery.get("wilson_low") or 0.0) < float(GATE_CONFIG["discovery_min_wilson_low"]):
        missed.append("discovery_min_wilson_low")
    if GATE_CONFIG["discovery_require_positive_ev"] and (discovery.get("ev") or 0.0) <= 0.0:
        missed.append("discovery_positive_ev")
    if discovery.get("distinct_days", 0) < int(GATE_CONFIG["discovery_min_days"]):
        missed.append("discovery_min_days")
    if discovery.get("max_asset_share", 1.0) > float(GATE_CONFIG["max_single_asset_share"]):
        missed.append("discovery_asset_concentration")
    discovery_assets = discovery.get("assets") or {}
    nonneg_discovery = sum(
        1 for bucket in discovery_assets.values()
        if bucket.get("n", 0) >= 10 and bucket.get("nonnegative")
    )
    if nonneg_discovery < 4:
        missed.append("discovery_per_asset_consistency")
    if holdout.get("n", 0) < int(GATE_CONFIG["holdout_min_pooled"]):
        missed.append("holdout_min_pooled")
    if (holdout.get("win_rate") or 0.0) <= float(GATE_CONFIG["holdout_min_win_rate"]):
        missed.append("holdout_win_rate")
    if GATE_CONFIG["holdout_require_positive_ev"] and (holdout.get("ev") or 0.0) <= 0.0:
        missed.append("holdout_positive_ev")
    if holdout.get("max_asset_share", 1.0) > float(GATE_CONFIG["max_single_asset_share"]):
        missed.append("holdout_asset_concentration")
    holdout_assets = holdout.get("assets") or {}
    holdout_nonneg = sum(
        1 for bucket in holdout_assets.values()
        if bucket.get("n", 0) >= 5 and bucket.get("nonnegative")
    )
    holdout_assets_with_n = sum(1 for bucket in holdout_assets.values() if bucket.get("n", 0) >= 5)
    if holdout_assets_with_n < 3 or holdout_nonneg < int(GATE_CONFIG["holdout_min_nonnegative_assets"]):
        missed.append("holdout_per_asset_consistency")
    if live.get("n", 0) >= int(GATE_CONFIG["live_min_n_for_veto"]) and (live.get("ev") or 0.0) < 0.0:
        missed.append("live_negative_ev")
    if not missed:
        return "validated", "medium", []
    discovery_promising = (
        discovery.get("n", 0) >= int(GATE_CONFIG["watch_min_discovery_pooled"])
        and (discovery.get("win_rate") or 0.0) >= 0.5
        and (discovery.get("ev") or 0.0) >= 0.0
    )
    if discovery_promising:
        return "watch", "low", missed
    return "excluded", "none", missed


def cmd_validate(args: argparse.Namespace) -> int:
    paths = _paths(args.version)
    playbook_payload = _read_json(paths["draft_playbook"])
    scorecard = _read_json(paths["draft_scorecard"])
    frame = _load_discovery(args.version, assets=args.assets)
    split_rows = {
        split: _rows_for_split(frame, split)
        for split in ("discovery", "holdout", "live_validation")
    }
    validation: Dict[str, Any] = {
        "version": args.version,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "playbook_id": playbook_payload["playbook_id"],
        "gates": GATE_CONFIG,
        "playbooks": {},
        "excluded": [],
    }
    for playbook in playbook_payload["playbooks"]:
        pb_id = str(playbook["id"])
        study: Dict[str, Any] = {}
        scorecard_study: Dict[str, Any] = {}
        raw_matched_by_split: Dict[str, List[Dict[str, Any]]] = {}
        for split, rows in split_rows.items():
            matched = _matched_split(rows, playbook)
            raw_matched_by_split[split] = matched
            stats = _labelled_stats(matched)
            selected = _score_selected(matched, playbook, scorecard)
            selected_stats = _labelled_stats(selected)
            stats["scorecard_selected"] = selected_stats
            if split == "holdout":
                stats["simulated_scorecard"] = _simulate_holdout(rows, playbook, scorecard)
            study[split] = stats
            scorecard_study[split] = selected_stats
        # The tradeable unit is the playbook + scorecard selection.  Gates are
        # evaluated on that selected set; raw matched stats stay in evidence.
        status, confidence, missed = _gates_for_playbook(
            scorecard_study, scorecard_study["live_validation"]
        )
        playbook["status"] = status
        playbook["confidence"] = confidence
        playbook["missed_gates"] = missed
        playbook["evidence"] = {
            "discovery": study["discovery"],
            "holdout": study["holdout"],
            "live_validation": study["live_validation"],
            "scorecard_selected": scorecard_study,
        }
        validation["playbooks"][pb_id] = {
            "name": playbook.get("name"),
            "status": status,
            "confidence": confidence,
            "missed_gates": missed,
            "evidence": playbook["evidence"],
        }
    # Coverage of all candidate families (event_id:reading).
    covered_families = set()
    for playbook in playbook_payload["playbooks"]:
        dna = playbook.get("dna") or {}
        for event_id in dna.get("event_ids") or []:
            for reading in dna.get("readings") or []:
                covered_families.add(f"{event_id}:{reading}")
    expected_families = {
        f"{event_id}:{reading}"
        for event_id in (1, 2, 3, 4, 5)
        for reading in ("rotation", "continuation")
    }
    missing_families = sorted(expected_families - covered_families)
    if missing_families:
        for family in missing_families:
            event_id, reading = family.split(":", 1)
            playbook_payload["excluded"].append(
                {"dna": family, "reason": "missing playbook template"}
            )
    for playbook in playbook_payload["playbooks"]:
        if playbook["status"] == "excluded":
            playbook_payload["excluded"].append(
                {
                    "dna": f"{playbook['dna']['event_ids'][0]}:{playbook['dna']['readings'][0]}",
                    "playbook_id": playbook["id"],
                    "reason": "missed promotion gates",
                    "missed_gates": playbook.get("missed_gates", []),
                }
            )
    playbook_payload["status"] = "validated"
    playbook_payload["validated_at"] = datetime.now(timezone.utc).isoformat()
    # Carry scorecard stats/statuses separately; scorecard remains decoupled.
    scorecard["playbook_status"] = {
        pb_id: entry["status"] for pb_id, entry in validation["playbooks"].items()
    }
    scorecard["validated_at"] = playbook_payload["validated_at"]
    _write_json(paths["validated_playbook"], playbook_payload)
    _write_json(paths["validated_scorecard"], scorecard)
    _write_json(paths["validation_json"], validation)
    lines = [
        f"# Playbook validation — {args.version}",
        "",
        f"Playbook: `{playbook_payload['playbook_id']}`",
        "",
        "Gate evaluation is on the scorecard-selected set (playbook + scorecard).",
        "",
        "| Playbook | Status | Conf | Disc sel n | Disc win% | Disc EV | Holdout sel n | Holdout win% | Holdout EV | Live sel n | Matched disc/hold | Missed gates |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for playbook in playbook_payload["playbooks"]:
        evidence = playbook.get("evidence") or {}
        disc = (evidence.get("discovery") or {}).get("scorecard_selected") or {}
        hold = (evidence.get("holdout") or {}).get("scorecard_selected") or {}
        live = (evidence.get("live_validation") or {}).get("scorecard_selected") or {}
        matched_disc = (evidence.get("discovery") or {}).get("n", 0)
        matched_hold = (evidence.get("holdout") or {}).get("n", 0)
        lines.append(
            f"| {playbook['id']} | {playbook['status']} | {playbook['confidence']} | "
            f"{disc.get('n', 0)} | {_fmt_pct(disc.get('win_rate'))} | {_fmt_num(disc.get('ev'))} | "
            f"{hold.get('n', 0)} | {_fmt_pct(hold.get('win_rate'))} | {_fmt_num(hold.get('ev'))} | "
            f"{live.get('n', 0)} | {matched_disc}/{matched_hold} | "
            f"{', '.join(playbook.get('missed_gates') or []) or '-'} |"
        )
    lines.extend(["", "A playbook is not evidence of an edge; all statistics are replay statistics."])
    paths["validation_md"].write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"validation written: {paths['validation_md']} / {paths['validation_json']}")
    for playbook in playbook_payload["playbooks"]:
        print(f"  {playbook['id']}: {playbook['status']} missed={playbook.get('missed_gates')}")
    return 0


def _render_review_row(row: Mapping[str, Any]) -> List[str]:
    def g(field: str) -> Any:
        return row.get(field)

    lines = [
        f"- **{row.get('asset')}** {row.get('day')} `{row.get('direction')} {row.get('reading')}` "
        f"event={row.get('event_id')} trigger={row.get('trigger_level')} "
        f"entry={row.get('entry_price')} outcome=**{row.get('outcome')}** "
        f"delta_pips={row.get('delta_pips')}",
        f"  - Location: {g('location.position_vs_value')} zone={g('location.zone_3')} "
        f"dist_poc_atr={g('location.distances_atr.dist_poc_3_atr')} "
        f"outside_atr={g('location.outside_value_atr')}",
        f"  - Auction: {g('auction_state.label')} ({g('auction_state.rule_id')}) — "
        f"{g('auction_state.explanation')}",
        f"  - Structure: {g('structure.short_term')} / {g('structure.breakout_state')} "
        f"failed={g('structure.failed_breakout')}",
        f"  - Volatility: {g('volatility.state')} ATR%={g('volatility.atr_7_pct_price')} "
        f"range3/ATR={g('volatility.range_3_atr')}",
        f"  - 180s walk: {g('tick_walk_180s.trend_label')} "
        f"net={g('tick_walk_180s.net_move_points')} "
        f"net_atr3={g('tick_walk_180s.net_move_atr3')} "
        f"range_pos={g('tick_walk_180s.range_position')} "
        f"persist={g('tick_walk_180s.trend_persistence')} "
        f"last30={g('tick_walk_180s.final_30s_impulse_points')} "
        f"MFE/MAE={g('tick_walk_180s.max_favorable_excursion_points')}/"
        f"{g('tick_walk_180s.max_adverse_excursion_points')} "
        f"aligned={g('tick_walk_180s.aligned_with_side')} "
        f"against={g('tick_walk_180s.against_side')}",
        f"  - Session: {g('session.phase')} ({g('session.local')})",
    ]
    return lines


def cmd_walk(args: argparse.Namespace) -> int:
    paths = _paths(args.version)
    frame = _load_discovery(args.version, assets=args.assets)
    paths["walk"].mkdir(parents=True, exist_ok=True)
    source = (
        paths["validated_playbook"]
        if paths["validated_playbook"].is_file()
        else paths["draft_playbook"]
    )
    if args.from_draft and source.is_file():
        playbooks = _read_json(source)["playbooks"]
    else:
        playbooks = playbook_templates()
    discovery_rows = _rows_for_split(frame, "discovery")
    for playbook in playbooks:
        matched = _matched_split(discovery_rows, playbook)
        wins = [row for row in matched if row.get("outcome") == "win"]
        losses = [row for row in matched if row.get("outcome") == "loss"]
        samples: List[Dict[str, Any]] = []
        # Stratify examples across assets and outcomes.
        for group in (wins, losses):
            ordered = sorted(
                group,
                key=lambda row: (str(row.get("asset")), float(row.get("timestamp") or 0.0)),
            )
            step = max(1, len(ordered) // max(1, args.samples_per_group))
            samples.extend(ordered[::step][: args.samples_per_group])
        samples = sorted(samples, key=lambda row: float(row.get("timestamp") or 0.0))
        lines = [
            f"# Review packet — {playbook['id']}",
            "",
            f"Name: {playbook.get('name')}",
            f"Family: {playbook.get('dna')}",
            f"Matched discovery rows: {len(matched)} (wins={len(wins)}, losses={len(losses)})",
            "",
        ]
        for row in samples:
            lines.extend(_render_review_row(row))
            lines.append("")
        (paths["walk"] / f"{playbook['id']}.md").write_text(
            "\n".join(lines) + "\n", encoding="utf-8"
        )
    print(f"review packets written: {paths['walk']}")
    return 0


def cmd_freeze(args: argparse.Namespace) -> int:
    paths = _paths(args.version)
    if paths["config"].exists():
        raise SystemExit(
            f"refusing to overwrite frozen playbook bundle: {paths['config']}"
        )
    if not paths["validated_playbook"].is_file() or not paths["validated_scorecard"].is_file():
        raise SystemExit("run validate before freeze")
    playbook = _read_json(paths["validated_playbook"])
    scorecard = _read_json(paths["validated_scorecard"])
    playbook["status"] = "frozen"
    playbook["frozen_at"] = datetime.now(timezone.utc).isoformat()
    playbook["playbook_id"] = f"{playbook.get('playbook_id')}-{args.version}"
    playbook["version"] = args.version
    playbook["context_card_schema_version"] = CONTEXT_CARD_SCHEMA_VERSION
    playbook["policy_version"] = "1"
    scorecard["playbook_id"] = playbook["playbook_id"]
    scorecard["playbook_version"] = args.version
    scorecard["frozen_at"] = playbook["frozen_at"]
    paths["config"].mkdir(parents=True, exist_ok=True)
    playbook_path = paths["config"] / "playbook.json"
    scorecard_path = paths["config"] / "scorecard.json"
    _write_json(playbook_path, playbook)
    _write_json(scorecard_path, scorecard)
    manifest = {
        "schema_version": PLAYBOOK_SCHEMA_VERSION,
        "tool_version": TOOL_VERSION,
        "playbook_id": playbook["playbook_id"],
        "version": args.version,
        "status": "frozen",
        "frozen_at": playbook["frozen_at"],
        "playbook_sha256": _sha256(playbook_path),
        "scorecard_sha256": _sha256(scorecard_path),
        "context_card_schema_version": playbook["context_card_schema_version"],
        "policy_version": playbook["policy_version"],
        "asset_scope": playbook.get("asset_scope", list(ASSETS)),
        "provenance": playbook.get("provenance", {}),
        "gates": playbook.get("gates", GATE_CONFIG),
        "splits": date_ranges(),
        "corpus_inventory": str(paths["inventory"]),
        "scan_manifest": str(paths["scan_manifest"]),
        "reports": {
            "validation_json": str(paths["validation_json"]),
            "validation_md": str(paths["validation_md"]),
            "profile_md": str(paths["profile_md"]),
            "profile_json": str(paths["profile_json"]),
            "review_packets": str(paths["walk"]),
        },
        "status_counts": dict(
            Counter(str(item.get("status")) for item in playbook.get("playbooks") or [])
        ),
    }
    _write_json(paths["config"] / "manifest.json", manifest)
    # Copy validation/profile into data report paths for convenience.
    if paths["validation_md"].is_file():
        paths["report_md"].write_text(paths["validation_md"].read_text(encoding="utf-8"), encoding="utf-8")
    if paths["validation_json"].is_file():
        paths["report_json"].write_text(paths["validation_json"].read_text(encoding="utf-8"), encoding="utf-8")
    print(f"frozen playbook bundle written: {paths['config']}")
    print(f"  playbook_sha256={manifest['playbook_sha256']}")
    print(f"  scorecard_sha256={manifest['scorecard_sha256']}")
    print(f"  status_counts={manifest['status_counts']}")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    config_root = ROOT / "config" / "playbooks" / args.version
    manifest_path = config_root / "manifest.json"
    if not manifest_path.is_file():
        raise SystemExit(f"missing frozen bundle: {manifest_path}")
    manifest = _read_json(manifest_path)
    errors: List[str] = []
    for name, key in (
        ("playbook.json", "playbook_sha256"),
        ("scorecard.json", "scorecard_sha256"),
    ):
        path = config_root / name
        if not path.is_file():
            errors.append(f"missing {path}")
            continue
        actual = _sha256(path)
        if actual != manifest.get(key):
            errors.append(f"{name} hash mismatch: {actual} != {manifest.get(key)}")
    if errors:
        for error in errors:
            print(f"verify: {error}", file=sys.stderr)
        return 2
    print(f"verify ok: {config_root} playbook={manifest['playbook_id']} version={manifest['version']}")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    root = ROOT / "config" / "playbooks"
    if not root.is_dir():
        print("no frozen playbooks found")
        return 0
    for version_dir in sorted(path for path in root.iterdir() if path.is_dir()):
        manifest_path = version_dir / "manifest.json"
        if not manifest_path.is_file():
            print(f"{version_dir.name}: incomplete")
            continue
        manifest = _read_json(manifest_path)
        print(
            f"{version_dir.name}: id={manifest.get('playbook_id')} "
            f"frozen={manifest.get('frozen_at')} counts={manifest.get('status_counts')}"
        )
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    config_root = ROOT / "config" / "playbooks" / args.version
    playbook = _read_json(config_root / "playbook.json")
    if args.json:
        print(json.dumps(playbook, indent=2, sort_keys=True))
        return 0
    print(f"# {playbook.get('playbook_id')} ({playbook.get('status')})")
    print()
    for item in playbook.get("playbooks") or []:
        evidence = item.get("evidence") or {}
        disc_raw = evidence.get("discovery") or {}
        hold_raw = evidence.get("holdout") or {}
        disc = disc_raw.get("scorecard_selected") or disc_raw
        hold = hold_raw.get("scorecard_selected") or hold_raw
        print(
            f"- {item.get('id')}: {item.get('name')} [{item.get('status')}/{item.get('confidence')}] "
            f"disc sel n={disc.get('n')} wr={_fmt_pct(disc.get('win_rate'))} ev={_fmt_num(disc.get('ev'))} "
            f"(matched {disc_raw.get('n')}) | "
            f"hold sel n={hold.get('n')} wr={_fmt_pct(hold.get('win_rate'))} ev={_fmt_num(hold.get('ev'))} "
            f"(matched {hold_raw.get('n')})"
        )
        missed = item.get("missed_gates") or []
        if missed:
            print(f"  missed: {', '.join(missed)}")
    return 0


# ---------------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools playbook",
        description="Create versioned event playbooks and manual scorecards from tick data.",
    )
    parser.add_argument("--settings", default="settings.json")
    parser.add_argument("--version", default=PLAYBOOK_VERSION_DEFAULT)
    sub = parser.add_subparsers(dest="command", required=True)

    inventory = sub.add_parser("inventory", help="Audit tick corpora and write corpus manifest")
    inventory.add_argument("--version", default=PLAYBOOK_VERSION_DEFAULT)

    scan = sub.add_parser("scan", help="Scan tick corpora into card-enriched discovery parquet")
    scan.add_argument("--version", default=PLAYBOOK_VERSION_DEFAULT)
    scan.add_argument("--assets", nargs="*", default=None)
    scan.add_argument("--force", action="store_true")

    profile = sub.add_parser("profile", help="Profile candidate families by context")
    profile.add_argument("--version", default=PLAYBOOK_VERSION_DEFAULT)
    profile.add_argument("--assets", nargs="*", default=None)

    walk = sub.add_parser("walk", help="Generate chronological historical review packets")
    walk.add_argument("--version", default=PLAYBOOK_VERSION_DEFAULT)
    walk.add_argument("--assets", nargs="*", default=None)
    walk.add_argument("--from-draft", action="store_true", default=True)
    walk.add_argument("--samples-per-group", type=int, default=4)

    draft = sub.add_parser("draft", help="Draft playbook entries from discovery data")
    draft.add_argument("--version", default=PLAYBOOK_VERSION_DEFAULT)
    draft.add_argument("--assets", nargs="*", default=None)

    calibrate = sub.add_parser(
        "calibrate-scorecard", help="Calibrate the initial manual scorecard on discovery"
    )
    calibrate.add_argument("--version", default=PLAYBOOK_VERSION_DEFAULT)
    calibrate.add_argument("--assets", nargs="*", default=None)

    validate = sub.add_parser("validate", help="Validate draft playbook on holdout/live data")
    validate.add_argument("--version", default=PLAYBOOK_VERSION_DEFAULT)
    validate.add_argument("--assets", nargs="*", default=None)

    freeze = sub.add_parser("freeze", help="Write immutable versioned playbook bundle")
    freeze.add_argument("--version", default=PLAYBOOK_VERSION_DEFAULT)

    verify = sub.add_parser("verify", help="Verify frozen bundle hashes")
    verify.add_argument("--version", default=PLAYBOOK_VERSION_DEFAULT)

    list_cmd = sub.add_parser("list", help="List frozen playbook versions")
    list_cmd.set_defaults(version=None)

    show = sub.add_parser("show", help="Show a frozen playbook summary")
    show.add_argument("--version", default=PLAYBOOK_VERSION_DEFAULT)
    show.add_argument("--json", action="store_true")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    args = _parser().parse_args(list(argv) if argv is not None else None)
    try:
        if args.command == "inventory":
            return cmd_inventory(args)
        if args.command == "scan":
            return cmd_scan(args)
        if args.command == "profile":
            return cmd_profile(args)
        if args.command == "walk":
            return cmd_walk(args)
        if args.command == "draft":
            return cmd_draft(args)
        if args.command == "calibrate-scorecard":
            return cmd_calibrate_scorecard(args)
        if args.command == "validate":
            return cmd_validate(args)
        if args.command == "freeze":
            return cmd_freeze(args)
        if args.command == "verify":
            return cmd_verify(args)
        if args.command == "list":
            return cmd_list(args)
        if args.command == "show":
            return cmd_show(args)
    except (OSError, ValueError, SettingsError) as exc:
        print(f"playbook: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
