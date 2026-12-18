"""Signal reports, datasets, and package training.

``report`` builds non-overlapping bar-close decisions from the broker candle
corpus, applies the same rule gate the runtime uses, and prints the numbers the
validation gate needs. ``dataset``/``train``/``evaluate`` build the event or
cycle corpus, fit a package, and score it. Nothing here claims an edge.
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, List, Optional, Sequence

from engines.data.candles import CANDLE_SECONDS, CandleSnapshot
from engines.market.assets import AssetRegistry, default_registry_path, names_match
from engines.signal.cycle_driven.calibration import CycleDrivenCalibration
from engines.signal.cycle_driven.dataset import CycleSample
from engines.signal.cycle_driven.dataset_bar import BarDataset, build_bar_samples
from engines.signal.cycle_driven.features import (
    FEATURE_SCHEMA_VERSION as CYCLE_FEATURE_SCHEMA_VERSION,
)
from engines.signal.cycle_driven.package_training import train_cycle_package
from engines.signal.event_driven.bar_stream import close_ticks, grid_name
from engines.signal.event_driven.calibration import EventDrivenCalibration
from engines.signal.event_driven.package_training import train_two_model_package
from engines.signal.event_driven.reentry import CHAIN_NAMES
from engines.signal.event_driven.replay import build_event_dataset
from engines.signal.event_driven.v5_dataset import build_v5_dataset
from engines.signal.event_driven.v5_training import train_v5_package
from engines.signal.event_driven.trade_classification import (
    CANDIDATE_POLICIES,
    CANDIDATE_POLICY_EDGE_ROTATION,
    CANDIDATE_POLICY_FULL,
)
from engines.storage.history_csv import read_candles, safe_asset_name
from settings import load_settings

from tools.history_data.storage import candles_path
from tools.signal import tier_profiles

DEFAULT_SIZE = 60
DEFAULT_PAYOUT = 0.86


@dataclass(frozen=True)
class Segment:
    name: str
    candles: List[CandleSnapshot]


def _wilson(wins: int, n: int, z: float = 1.96) -> tuple[Optional[float], Optional[float]]:
    if n <= 0:
        return None, None
    p = wins / n
    denominator = 1.0 + z * z / n
    center = (p + z * z / (2 * n)) / denominator
    margin = z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n) / denominator
    return max(0.0, center - margin), min(1.0, center + margin)


def _read_candles(path: Path, size: int) -> List[CandleSnapshot]:
    import csv

    candles: List[CandleSnapshot] = []
    if not path.is_file():
        return candles
    with path.open("r", encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            try:
                if int(float(row.get("size", size))) != size:
                    continue
                candles.append(
                    CandleSnapshot(
                        start_timestamp=float(row["start"]),
                        open=float(row["open"]),
                        high=float(row["high"]),
                        low=float(row["low"]),
                        close=float(row["close"]),
                        tick_count=0,
                        ticks=(),
                        source="broker_seed",
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue
    candles.sort(key=lambda candle: candle.start_timestamp)
    deduped: List[CandleSnapshot] = []
    for candle in candles:
        if deduped and candle.start_timestamp == deduped[-1].start_timestamp:
            continue
        deduped.append(candle)
    return deduped


def _segments(candles: Sequence[CandleSnapshot]) -> List[Segment]:
    segments: List[Segment] = []
    current: List[CandleSnapshot] = []
    current_day = None
    for candle in candles:
        day = datetime.fromtimestamp(candle.start_timestamp, tz=timezone.utc).date()
        broken = bool(current) and (
            candle.start_timestamp - current[-1].start_timestamp != CANDLE_SECONDS
        )
        if broken or (current and day != current_day):
            segments.append(_segment(current))
            current = []
        current.append(candle)
        current_day = day
    if current:
        segments.append(_segment(current))
    return segments


def _segment(candles: Sequence[CandleSnapshot]) -> Segment:
    day = datetime.fromtimestamp(candles[0].start_timestamp, tz=timezone.utc)
    name = f"{day:%Y-%m-%d}"
    return Segment(name=name, candles=list(candles))


def _dataset_for(
    segments: Iterable[Segment],
    calibration: CycleDrivenCalibration,
    *,
    tick_size: float,
    payout: float,
) -> tuple[List[Any], int, List[Segment]]:
    samples: List[Any] = []
    candidates = 0
    used: List[Segment] = []
    for segment in segments:
        if len(segment.candles) < 10:
            continue
        dataset: BarDataset = build_bar_samples(
            segment.candles,
            session=segment.name,
            calibration=calibration,
            tick_size=tick_size,
            payout=payout,
        )
        candidates += dataset.candidates
        if dataset.samples:
            used.append(segment)
            samples.extend(dataset.samples)
    return samples, candidates, used


def _report(
    settings,
    *,
    asset: str,
    size: int,
    payout: float,
    limit_segments: Optional[int],
) -> dict[str, Any]:
    calibration = CycleDrivenCalibration.load(
        str(settings.resolve(settings.signal.calibration_path))
    )
    if calibration.trigger_mode != "bar":
        raise SystemExit(
            "this report is bars-only; set trigger_mode='bar' in the calibration"
        )
    if payout + 1e-9 < calibration.payout_floor:
        raise SystemExit(
            f"payout {payout:.4f} is below the calibration floor "
            f"{calibration.payout_floor:.4f}"
        )
    root = settings.storage.history_root
    path = candles_path(root, asset, size)
    candles = _read_candles(path, size)
    if not candles:
        raise SystemExit(f"no {size}s candles for {asset} at {path}")
    segments = _segments(candles)
    if limit_segments:
        segments = segments[-limit_segments:]
    tick_size = calibration.tick_size(asset)
    samples, candidates, used = _dataset_for(
        segments,
        calibration,
        tick_size=tick_size,
        payout=payout,
    )

    wins = sum(1 for sample in samples if sample.win)
    flats = sum(1 for sample in samples if sample.ret == 0.0)
    n = len(samples)
    rate = wins / n if n else None
    low, high = _wilson(wins, n)
    break_even = 1.0 / (1.0 + payout)
    ev = (rate * (1.0 + payout) - 1.0) if rate is not None else None

    by_session: dict[str, dict[str, Any]] = {}
    for sample in samples:
        bucket = by_session.setdefault(sample.session, {"n": 0, "wins": 0})
        bucket["n"] += 1
        bucket["wins"] += 1 if sample.win else 0
    for bucket in by_session.values():
        bucket["rate"] = bucket["wins"] / bucket["n"] if bucket["n"] else None
    positive_sessions = sum(
        1
        for bucket in by_session.values()
        if bucket["n"] >= 20 and (bucket["rate"] or 0.0) > break_even
    )
    up_candles = sum(
        1
        for segment in segments
        for candle in segment.candles
        if candle.close > candle.open
    )
    total_candles = sum(len(segment.candles) for segment in segments)

    return {
        "asset": asset,
        "size": size,
        "calibration": str(settings.resolve(settings.signal.calibration_path)),
        "trigger_mode": calibration.trigger_mode,
        "mode": calibration.mode,
        "rule": {
            "payout_floor": calibration.payout_floor,
            "min_probability": calibration.min_probability,
            "rule_probability": calibration.rule_probability,
            "streak": {
                name: getattr(calibration.streak, name)
                for name in calibration.streak.__dataclass_fields__
            },
            "cycle_window": calibration.cycle.window,
        },
        "candles": total_candles,
        "segments": len(segments),
        "segments_used": len(used),
        "candidates": candidates,
        "selected": n,
        "coverage": (n / candidates) if candidates else None,
        "wins": wins,
        "flats": flats,
        "win_rate": rate,
        "wilson95_low": low,
        "wilson95_high": high,
        "payout": payout,
        "break_even": break_even,
        "ev_per_trade": ev,
        "positive_sessions": positive_sessions,
        "unconditional_up_rate": (
            up_candles / total_candles if total_candles else None
        ),
        "sessions": dict(sorted(by_session.items())),
        "settlement": "bar_close(entry+60s candle close; not a tick observation)",
    }


def _print_report(report: dict[str, Any]) -> None:
    def pct(value: Optional[float]) -> str:
        return "n/a" if value is None else f"{value * 100:.2f}%"

    print(f"asset              {report['asset']} ({report['size']}s candles)")
    print(f"calibration        {report['calibration']}")
    print(f"engine             cycle_driven mode={report['mode']} "
          f"trigger={report['trigger_mode']}")
    print(f"candles            {report['candles']} in {report['segments']} segments "
          f"({report['segments_used']} used)")
    print(f"candidates         {report['candidates']}")
    print(f"selected           {report['selected']} "
          f"(coverage {pct(report['coverage'])})")
    print(f"wins / flats       {report['wins']} / {report['flats']}")
    print(f"win rate           {pct(report['win_rate'])} "
          f"[{pct(report['wilson95_low'])}, {pct(report['wilson95_high'])}]")
    print(f"payout / break-even {report['payout']:.2f} / "
          f"{pct(report['break_even'])}")
    print(f"EV per trade       {pct(report['ev_per_trade'])}")
    print(f"positive sessions  {report['positive_sessions']}")
    print(f"up-candle base     {pct(report['unconditional_up_rate'])}")
    print(f"settlement         {report['settlement']}")
    if report["sessions"]:
        print("")
        print("session                      n    wins   rate")
        for name, bucket in report["sessions"].items():
            print(f"{name:<28} {bucket['n']:>4} {bucket['wins']:>6}   "
                  f"{pct(bucket['rate'])}")
    print("")
    print("This is a rule report, not evidence of an edge. Gate on the Wilson")
    print("lower bound above break-even on an untouched forward sample.")


def _sample_row(sample: CycleSample) -> dict[str, Any]:
    return {
        "session": sample.session,
        "timestamp": sample.timestamp,
        "decision_time": sample.decision_time,
        "entry_time": sample.entry_time,
        "entry_price": sample.entry_price,
        "streak_length": sample.streak_length,
        "streak_direction": sample.streak_direction,
        "cycle_position": sample.cycle_position,
        "cycle_shape": sample.cycle_shape,
        "trigger_kind": sample.trigger_kind,
        "trigger_state": sample.trigger_state,
        "direction": sample.direction,
        "features": dict(sample.features),
        "ret": sample.ret,
        "up": sample.up,
    }


def _asset_identity(settings, asset: Optional[str]) -> str:
    """The settings symbol when the requested asset is the configured one.

    History folders and CLI arguments use the broker name (``BCHUSD-OTC``);
    artifacts are pinned to the identity the runtime gates on
    (``BCHUSD_otc``). Anything else keeps the caller's spelling.
    """
    if not asset:
        return settings.asset.symbol
    if names_match(asset, settings.asset.symbol):
        return settings.asset.symbol
    return asset


def _read_dataset(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"cannot read dataset {path}: {exc}") from exc
    if not isinstance(payload, dict) or payload.get("engine") != "cycle_driven":
        raise SystemExit(f"{path} is not a cycle_driven dataset")
    return payload


def _samples(payload: dict[str, Any]) -> List[CycleSample]:
    samples = []
    for row in payload.get("samples") or []:
        samples.append(
            CycleSample(
                session=str(row["session"]),
                timestamp=float(row["timestamp"]),
                decision_time=float(row["decision_time"]),
                entry_time=float(row["entry_time"]),
                entry_price=float(row["entry_price"]),
                streak_length=int(row["streak_length"]),
                streak_direction=int(row["streak_direction"]),
                cycle_position=float(row["cycle_position"]),
                cycle_shape=str(row["cycle_shape"]),
                trigger_kind=str(row["trigger_kind"]),
                trigger_state=str(row["trigger_state"]),
                direction=int(row["direction"]),
                features={name: float(value) for name, value in row["features"].items()},
                ret=float(row["ret"]),
                up=bool(row["up"]),
            )
        )
    return samples


def _build_dataset(args: argparse.Namespace, settings) -> int:
    if args.engine == "event_driven":
        return _build_event_dataset(args, settings)
    if args.engine != "cycle_driven":
        raise SystemExit(
            "only cycle_driven has a bars-only dataset; event_driven needs the "
            "live tick corpus"
        )
    calibration = CycleDrivenCalibration.load(
        str(
            settings.resolve(
                args.calibration or settings.signal.calibration_path
            )
        )
    )
    if calibration.trigger_mode != "bar":
        raise SystemExit("cycle dataset requires trigger_mode='bar'")
    if args.payout + 1e-9 < calibration.payout_floor:
        raise SystemExit(
            f"payout {args.payout:.4f} is below the calibration floor "
            f"{calibration.payout_floor:.4f}"
        )
    asset = args.asset or "BCHUSD-OTC"
    candles = _read_candles(
        candles_path(settings.storage.history_root, asset, args.size), args.size
    )
    if not candles:
        raise SystemExit(f"no {args.size}s candles for {asset}")
    segments = _segments(candles)
    samples: List[CycleSample] = []
    for segment in segments:
        if len(segment.candles) < 10:
            continue
        dataset = build_bar_samples(
            segment.candles,
            session=segment.name,
            calibration=calibration,
            tick_size=calibration.tick_size(asset),
            payout=args.payout,
        )
        samples.extend(dataset.samples)
    if not samples:
        raise SystemExit("the calibration produced no samples")
    output = (
        Path(args.output)
        if args.output
        else settings.storage.datasets_root / asset / "cycle_bar.jsonl"
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "dataset_schema_version": 1,
        "engine": "cycle_driven",
        "feature_schema_version": CYCLE_FEATURE_SCHEMA_VERSION,
        "asset": asset,
        "payout": float(args.payout),
        "trigger_mode": calibration.trigger_mode,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "samples": [_sample_row(sample) for sample in samples],
    }
    output.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    wins = sum(1 for sample in samples if sample.win)
    print(
        f"dataset {output}\n"
        f"asset={asset} rows={len(samples)} wins={wins} "
        f"rate={wins / len(samples) * 100:.2f}% payout={args.payout:.2f}"
    )
    return 0


def _bar_paths(settings, asset: str, size: int) -> list[Path]:
    registry = AssetRegistry.load(default_registry_path(settings.repo_root))
    entry = registry.find(asset)
    folder = safe_asset_name(entry.name if entry is not None else asset)
    return [settings.storage.history_root / folder / f"candles-{int(size)}s.csv"]


def _read_bars(paths: list[Path], size: int):
    candles: list = []
    missing: list[Path] = []
    for path in paths:
        if not path.is_file():
            missing.append(path)
            continue
        candles.extend(read_candles(path, size=size, limit=None))
    if missing and not candles:
        raise SystemExit(
            "no bar file found: " + ", ".join(str(path) for path in missing)
        )
    candles.sort(key=lambda candle: candle.start_timestamp)
    deduped = []
    for candle in candles:
        if deduped and candle.start_timestamp == deduped[-1].start_timestamp:
            continue
        deduped.append(candle)
    return deduped


def _build_event_dataset(args: argparse.Namespace, settings) -> int:
    calibration = EventDrivenCalibration.load(
        str(settings.resolve(args.calibration)) if args.calibration else None
    )
    asset = _asset_identity(settings, args.asset)
    try:
        pip_size = calibration.pip_size(asset)
        min_tick = calibration.min_tick_size(asset)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    feature_schema = str(getattr(args, "feature_schema", "v4") or "v4")
    lane_schedule = None
    try:
        lane_schedule = settings.lane(asset).asset.schedule
    except Exception:
        lane_schedule = None
    output = (
        Path(args.output)
        if args.output
        else settings.storage.datasets_root
        / asset
        / ("event_v5.jsonl" if feature_schema == "v5" else "event.jsonl")
    )
    ticks = list(args.ticks or [])
    if ticks:
        source = "live_ticks"
        try:
            import csv as _csv
            with Path(ticks[0]).open("r", encoding="utf-8", newline="") as handle:
                reader = _csv.DictReader(handle)
                if "provenance" in (reader.fieldnames or []):
                    first = next(reader, None)
                    if first and "synthetic" in str(first.get("provenance", "")):
                        source = "synthetic_ticks"
        except OSError:
            pass
        if feature_schema == "v5":
            stats = build_v5_dataset(
                asset=asset,
                output_path=output,
                pip_size=pip_size,
                min_tick_size=min_tick,
                tick_files=[Path(path) for path in ticks],
                schedule=lane_schedule,
                provenance_source=source,
                provenance_extra={
                    "files": [str(path) for path in ticks],
                    "observation_grid": "tick",
                },
                max_tick_delay_seconds=(
                    2.0 if args.max_tick_delay is None else args.max_tick_delay
                ),
                repo_root=settings.repo_root,
            )
            grid = "tick"
            print(
                f"dataset {output}\n"
                f"asset={asset} grid={grid} schema=v5 points={stats.ticks_read} "
                f"events={stats.events_found} candidates={stats.candidates_found} "
                f"samples={stats.samples_written} "
                f"missing_labels={stats.samples_without_labels}"
            )
            return 0
        stats = build_event_dataset(
            [Path(path) for path in ticks],
            output,
            asset,
            pip_size,
            min_tick,
            max_tick_delay_seconds=(
                2.0 if args.max_tick_delay is None else args.max_tick_delay
            ),
            provenance={
                "source": source,
                "files": [str(path) for path in ticks],
                "observation_grid": "tick",
            },
        )
        grid = "tick"
    else:
        size = int(args.bar_size)
        paths = [Path(path) for path in args.bars] if args.bars else _bar_paths(
            settings, asset, size
        )
        candles = _read_bars(paths, size)
        if not candles:
            raise SystemExit(
                "no bars to expand; pass --bars FILE or harvest the asset first"
            )
        stream = close_ticks(candles, size=size)
        source_name = f"{paths[0].stem}" if len(paths) == 1 else f"bars-{size}s"
        grid = grid_name(size)
        if feature_schema == "v5":
            stats = build_v5_dataset(
                asset=asset,
                output_path=output,
                pip_size=pip_size,
                min_tick_size=min_tick,
                tick_sources=[(source_name, stream)],
                schedule=lane_schedule,
                provenance_source="broker_5s" if size == 5 else f"broker_{size}s",
                provenance_extra={
                    "bar_size": size,
                    "expansion": grid,
                    "bar_files": [str(path) for path in paths],
                    "bars": len(candles),
                    "observation_grid": grid,
                },
                max_tick_delay_seconds=(
                    size + 0.5
                    if args.max_tick_delay is None
                    else args.max_tick_delay
                ),
                repo_root=settings.repo_root,
            )
            print(
                f"dataset {output}\n"
                f"asset={asset} grid={grid} schema=v5 points={stats.ticks_read} "
                f"events={stats.events_found} candidates={stats.candidates_found} "
                f"samples={stats.samples_written} "
                f"missing_labels={stats.samples_without_labels}"
            )
            return 0
        stats = build_event_dataset(
            output_path=output,
            asset=asset,
            pip_size=pip_size,
            min_tick_size=min_tick,
            max_tick_delay_seconds=(
                size + 0.5
                if args.max_tick_delay is None
                else args.max_tick_delay
            ),
            provenance={
                "source": "broker_5s" if size == 5 else f"broker_{size}s",
                "bar_size": size,
                "expansion": grid,
                "bar_files": [str(path) for path in paths],
                "bars": len(candles),
                "observation_grid": grid,
            },
            tick_sources=[(source_name, stream)],
        )
    print(
        f"dataset {output}\n"
        f"asset={asset} grid={grid} points={stats.ticks_read} "
        f"events={stats.events_found} samples={stats.samples_written} "
        f"missing_labels={stats.samples_without_labels}"
    )
    return 0


def _train(args: argparse.Namespace, settings) -> int:
    if args.engine == "event_driven":
        return _train_event(args, settings)
    if args.engine != "cycle_driven":
        raise SystemExit("unsupported engine")
    payload = _read_dataset(Path(args.dataset))
    samples = _samples(payload)
    if len(samples) < 10:
        raise SystemExit(f"dataset has {len(samples)} rows; need at least 10")
    split = int(len(samples) * 0.8)
    purge = 1
    train = samples[: max(1, split - purge)]
    test = samples[split:]
    if not train or not test:
        raise SystemExit("chronological split produced an empty side")
    output = Path(args.output)
    if output.exists() and not args.force:
        raise SystemExit(f"refusing to overwrite {output}; pass --force")
    metadata = train_cycle_package(
        train,
        test,
        output,
        payout=float(payload.get("payout", args.payout)),
        version=args.version,
        asset=_asset_identity(settings, args.asset),
    )
    print(
        f"package {output}\n"
        f"version={metadata['version']} train={metadata['train_samples']} "
        f"test={metadata['test_samples']} selected={metadata['selected_n']} "
        f"win_rate={metadata['win_rate']} wilson_low={metadata['wilson95_low']} "
        f"gate={metadata['gate']:.6f} positive_sessions={metadata['positive_sessions']}"
    )
    return 0


def _is_v5_dataset(path: Path) -> bool:
    try:
        with Path(path).open("r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                row = json.loads(line)
                return int(row.get("dataset_schema_version") or 0) == 8
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return False
    return False


def _train_event(args: argparse.Namespace, settings) -> int:
    dataset = Path(args.dataset)
    output_root = Path(args.output)
    asset = _asset_identity(settings, args.asset)
    package_dir = output_root / asset / args.version
    if package_dir.exists():
        if not args.force:
            raise SystemExit(
                f"refusing to overwrite {package_dir}; pass --force"
            )
        shutil.rmtree(package_dir)
    if _is_v5_dataset(dataset):
        result = train_v5_package(
            [dataset],
            output_root,
            [asset],
            args.version,
            allow_small_dataset=args.allow_small,
            payout_rate=float(args.payout),
            repo_root=settings.repo_root,
        )
        manifest_path = _write_event_manifest(
            settings,
            args,
            asset=asset,
            package_dir=Path(result.artifact_path),
        )
        print(
            f"package {result.artifact_path}\n"
            f"asset={result.asset} version={result.version} schema=v5 "
            f"directional={result.directional_samples} meta={result.meta_samples} "
            f"filter_threshold={result.filter_threshold}\n"
            f"manifest {manifest_path}"
        )
        return 0
    result = train_two_model_package(
        [dataset],
        output_root,
        [asset],
        args.version,
        tie_rule=args.tie_rule,
        allow_small_dataset=args.allow_small,
        payout_rate=float(args.payout),
        candidate_policy=args.candidate_policy,
    )
    manifest_path = _write_event_manifest(
        settings, args, asset=asset, package_dir=Path(result.artifact_path)
    )
    print(
        f"package {result.artifact_path}\n"
        f"asset={result.asset} version={result.version} "
        f"candidate_policy={args.candidate_policy} "
        f"directional={result.directional_samples} meta={result.meta_samples} "
        f"dead_band={result.dead_band} filter_threshold={result.filter_threshold}\n"
        f"manifest {manifest_path}"
    )
    return 0


def _dataset_grid(dataset_path: Path) -> str:
    """Observation grid recorded by the dataset builder."""

    try:
        with Path(dataset_path).open("r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                row = json.loads(line)
                provenance = row.get("provenance") or {}
                return str(provenance.get("observation_grid") or "tick")
    except (OSError, json.JSONDecodeError):
        return "tick"
    return "tick"


def _write_event_manifest(
    settings,
    args: argparse.Namespace,
    *,
    asset: str,
    package_dir: Path,
) -> Path:
    """Write the preflight manifest a trained event lane resolves.

    The trainer emits ``metadata.json`` only; the lane pins a manifest that names
    the asset, the artifact directory and the promotion scope it was validated
    for. A locally trained package is paper scope by construction: there is no
    live order path to promote it to.
    """
    metadata_path = package_dir / "metadata.json"
    metadata: dict[str, Any] = {}
    if metadata_path.is_file():
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            metadata = {}
    manifest = {
        "manifest_schema_version": 1,
        "engine": "event_driven",
        "asset": asset,
        "version": args.version,
        "artifact_path": str(package_dir.resolve()),
        "promotion_scope": "paper",
        "artifact_schema_version": metadata.get("artifact_schema_version"),
        "model_generation": metadata.get("model_generation") or (
            "v5" if metadata.get("artifact_schema_version") == 8 else "v4"
        ),
        "feature_schema_version": metadata.get("feature_schema_version"),
        "candidate_policy": metadata.get("candidate_policy"),
        "payout_rate": float(args.payout),
        "observation_grid": _dataset_grid(Path(args.dataset)),
        "training_dataset": str(Path(args.dataset).resolve()),
        "sample_limited": metadata.get("sample_limited"),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    target = (
        Path(settings.storage.manifest_root)
        / asset
        / f"{args.version}.json"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return target


def _promote(args: argparse.Namespace, settings) -> int:
    package_dir = Path(args.package)
    metadata_path = package_dir / "metadata.json"
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"cannot read {metadata_path}: {exc}") from exc
    asset = args.asset or (metadata.get("assets") or [None])[0]
    if not asset:
        raise SystemExit("promote needs --asset; metadata names no asset")
    if args.scope not in ("paper", "live"):
        raise SystemExit("promote --scope must be paper or live")
    manifest = {
        "manifest_schema_version": 1,
        "engine": "event_driven",
        "asset": asset,
        "version": args.version,
        "artifact_path": str(package_dir.resolve()),
        "promotion_scope": args.scope,
        "artifact_schema_version": metadata.get("artifact_schema_version"),
        "model_generation": metadata.get("model_generation") or (
            "v5" if metadata.get("artifact_schema_version") == 8 else "v4"
        ),
        "feature_schema_version": metadata.get("feature_schema_version"),
        "candidate_policy": metadata.get("candidate_policy"),
        "payout_rate": float(args.payout),
        "observation_grid": args.grid,
        "training_dataset": str(Path(args.dataset).resolve()) if args.dataset else None,
        "promotion_reason": args.reason,
        "sample_limited": metadata.get("sample_limited"),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    target = (
        Path(settings.storage.manifest_root) / asset / f"{args.version}.json"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(
        f"manifest {target}\n"
        f"asset={asset} version={args.version} scope={args.scope} "
        f"grid={args.grid}"
    )
    return 0


def _configured_reentry_chain(settings, asset: Optional[str]) -> Optional[str]:
    """Read the lane's signal set or calibration overlay re-entry chain."""

    try:
        view = settings.with_lane(asset) if asset else settings
        signal = view.signal
        if getattr(signal, "reentry_chain", None):
            return str(signal.reentry_chain)
        path = getattr(signal, "calibration_path", None)
        if path is None:
            return None
        resolved = settings.resolve(path)
        if not resolved.is_file():
            return None
        calibration = EventDrivenCalibration.load(str(resolved))
        return calibration.reentry_chain
    except (AttributeError, OSError, TypeError, ValueError):
        return None


def _configured_signal_cooldown(settings, asset: Optional[str]) -> Optional[float]:
    """Read the lane's signal cooldown for evaluation defaults."""

    try:
        view = settings.with_lane(asset) if asset else settings
        signal = view.signal
        value = getattr(signal, "signal_cooldown_seconds", None)
        if value is not None:
            return float(value)
        path = getattr(signal, "calibration_path", None)
        if path is None:
            return None
        resolved = settings.resolve(path)
        if not resolved.is_file():
            return None
        calibration = EventDrivenCalibration.load(str(resolved))
        return float(calibration.signal_cooldown_seconds)
    except (AttributeError, OSError, TypeError, ValueError):
        return None


def _evaluate(args: argparse.Namespace, settings) -> int:
    if args.engine != "event_driven":
        raise SystemExit(
            "cycle_driven evaluation is `tools signal report`; this command "
            "scores a trained event package"
        )
    from engines.signal.event_driven.session_eval import evaluate_package

    assets = [_asset_identity(settings, args.asset)] if args.asset else None
    reentry_chain = args.reentry_chain
    if reentry_chain is None:
        reentry_chain = _configured_reentry_chain(
            settings, assets[0] if assets else None
        )
    cooldown_seconds = args.cooldown_seconds
    if cooldown_seconds is None:
        cooldown_seconds = _configured_signal_cooldown(
            settings, assets[0] if assets else None
        )
    if cooldown_seconds is None:
        cooldown_seconds = 60.0
    payload = evaluate_package(
        Path(args.package),
        [Path(args.dataset)],
        assets=assets,
        payout_rate=float(args.payout),
        cooldown_seconds=float(cooldown_seconds),
        simulate=bool(args.simulate_execution),
        reentry_chain=reentry_chain,
    )
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    overall = payload["overall"]
    gate = 1.0 / (1.0 + float(payload["payout_rate"]))
    print(f"package            {payload['artifact']} ({payload['version']})")
    print(f"payout             {payload['payout_rate']:.2f} (gate {gate:.4f})")
    print(f"reentry_chain      {payload.get('reentry_chain', 'none')}")
    print(f"filter_threshold   {payload['filter_threshold']}")
    print(f"candidates         {overall['directional_candidates']}")
    print(f"filter_passed      {overall['filter_passed']}")
    print(f"coverage           {overall['filter_coverage']:.4f}")
    for name in ("filter_win_rate", "base_win_rate", "expected_value", "filter_auc"):
        value = overall.get(name)
        print(f"{name:<18} {'n/a' if value is None else value}")
    print(f"sessions           {', '.join(payload['sessions']) or 'none'}")
    placement = payload.get("placement")
    if placement:
        ci = placement.get("placed_ci95")
        print("placement")
        print(f"  passed           {placement['passed']}")
        print(f"  distinct_ts      {placement['distinct_timestamps']}")
        print(f"  placed           {placement['placed']} ({placement['placed_per_hour']}/h)")
        print(f"  skipped_open     {placement['skipped_open']}")
        print(f"  skipped_cooldown {placement['skipped_cooldown']}")
        print(f"  skipped_reentry  {placement.get('skipped_reentry', 0)}")
        print(f"  shadow_trades    {placement.get('shadow_trades', 0)}")
        rate = placement.get("placed_win_rate")
        print(f"  placed_win_rate  {'n/a' if rate is None else f'{rate * 100:.2f}%'}")
        if ci:
            print(f"  placed_ci95      [{ci[0] * 100:.2f}%, {ci[1] * 100:.2f}%]")
        print(f"  placed_ev        {placement.get('placed_expected_value')}")
        print(f"  placed_pnl_$1    {placement.get('placed_pnl_stake1')}")
        for day, row in (placement.get("by_day") or {}).items():
            print(
                f"  {day} placed={row['placed']} wins={row['wins']} "
                f"win_rate={row['win_rate']} pnl_$1={row['pnl_stake1']}"
            )
    print(
        "note               dataset evaluation, not a live result; "
        "payout is fixed at the configured rate"
    )
    return 0


def _inspect(args: argparse.Namespace) -> int:
    path = Path(args.package) / "metadata.json"
    try:
        metadata = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"cannot read {path}: {exc}") from exc
    print(json.dumps(metadata, indent=2, sort_keys=True))
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="tools signal")
    sub = parser.add_subparsers(dest="command")
    report = sub.add_parser("report", help="Bars-only cycle rule report")
    report.add_argument("--asset", default="BCHUSD-OTC")
    report.add_argument("--size", type=int, default=DEFAULT_SIZE)
    report.add_argument("--payout", type=float, default=DEFAULT_PAYOUT)
    report.add_argument("--limit-segments", type=int, default=None)
    report.add_argument("--json", action="store_true")

    dataset = sub.add_parser("dataset", help="Build a cycle bars-only dataset")
    dataset.add_argument("--engine", default="cycle_driven")
    dataset.add_argument("--asset", default=None)
    dataset.add_argument("--size", type=int, default=DEFAULT_SIZE)
    dataset.add_argument("--payout", type=float, default=DEFAULT_PAYOUT)
    dataset.add_argument("--output", default=None)
    dataset.add_argument("--calibration", default=None)
    dataset.add_argument(
        "--ticks",
        nargs="+",
        default=None,
        help="event_driven: live tick CSV files (TickStore or capture format)",
    )
    dataset.add_argument(
        "--bars",
        nargs="+",
        default=None,
        help=(
            "event_driven: broker bar CSV files; defaults to the stored "
            "--bar-size series for --asset"
        ),
    )
    dataset.add_argument(
        "--bar-size",
        type=int,
        default=5,
        help="event_driven: bar width in seconds when --bars is used",
    )
    dataset.add_argument(
        "--feature-schema",
        choices=("v4", "v5"),
        default="v4",
        help=(
            "event_driven dataset feature schema: v4 (legacy event rows) or "
            "v5 (canonical v5 candidate feature rows)"
        ),
    )
    dataset.add_argument(
        "--max-tick-delay",
        type=float,
        default=None,
        help="event_driven: maximum label tick delay (default: bar size + 0.5 for bars, 2.0 for ticks)",
    )

    train = sub.add_parser("train", help="Train a cycle package")
    train.add_argument("--engine", default="cycle_driven")
    train.add_argument("--dataset", required=True)
    train.add_argument("--output", required=True)
    train.add_argument("--version", default="v1")
    train.add_argument("--payout", type=float, default=DEFAULT_PAYOUT)
    train.add_argument("--force", action="store_true")
    train.add_argument("--calibration", default=None)
    train.add_argument("--asset", default=None)
    train.add_argument("--tie-rule", default="push")
    train.add_argument("--allow-small", action="store_true")
    train.add_argument(
        "--candidate-policy",
        choices=CANDIDATE_POLICIES,
        default=CANDIDATE_POLICY_FULL,
        help=(
            "event candidate universe: full (all five events and both readings) "
            "or edge_rotation (legacy v3: events 1/4/5 rotation only)"
        ),
    )

    inspect = sub.add_parser("inspect", help="Print a package manifest")
    inspect.add_argument("--package", required=True)

    evaluate = sub.add_parser(
        "evaluate", help="Score a trained event package on a dataset"
    )
    evaluate.add_argument("--engine", default="event_driven")
    evaluate.add_argument("--package", required=True)
    evaluate.add_argument("--dataset", required=True)
    evaluate.add_argument("--asset", default=None)
    evaluate.add_argument("--payout", type=float, default=DEFAULT_PAYOUT)
    evaluate.add_argument("--json", action="store_true")
    evaluate.add_argument(
        "--simulate-execution",
        action="store_true",
        help="apply one-open 60s and cooldown rules to passed candidates",
    )
    evaluate.add_argument(
        "--cooldown-seconds",
        type=float,
        default=None,
        help=(
            "override the calibration signal_cooldown_seconds for placement "
            "simulation (default: read from the lane calibration, else 60)"
        ),
    )
    evaluate.add_argument(
        "--reentry-chain",
        choices=CHAIN_NAMES,
        default=None,
        help=(
            "loss-streak re-entry chain (overrides the lane calibration; "
            "default: read the configured calibration chain)"
        ),
    )

    tier_profiles.add_parser(sub)

    promote = sub.add_parser(
        "promote", help="Write a manifest for an existing package at a new scope"
    )
    promote.add_argument("--package", required=True)
    promote.add_argument("--version", required=True)
    promote.add_argument("--scope", default="paper")
    promote.add_argument("--asset", default=None)
    promote.add_argument("--grid", required=True)
    promote.add_argument("--dataset", default=None)
    promote.add_argument("--reason", required=True)
    promote.add_argument("--payout", type=float, default=DEFAULT_PAYOUT)

    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "inspect":
        return _inspect(args)
    if args.command == "tier-profiles":
        return tier_profiles.run_tier_profiles(
            args, root=Path(__file__).resolve().parents[2]
        )
    if args.command not in ("report", "dataset", "train", "evaluate", "promote"):
        parser.print_help()
        return 2
    settings = load_settings(
        "settings.json", repo_root=Path(__file__).resolve().parents[2]
    )
    if args.command == "report":
        payload = _report(
            settings,
            asset=args.asset,
            size=args.size,
            payout=args.payout,
            limit_segments=args.limit_segments,
        )
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            _print_report(payload)
        return 0
    if args.command == "dataset":
        return _build_dataset(args, settings)
    if args.command == "evaluate":
        return _evaluate(args, settings)
    if args.command == "promote":
        return _promote(args, settings)
    return _train(args, settings)


if __name__ == "__main__":
    raise SystemExit(main())
