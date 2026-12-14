"""Bars-only cycle evaluation.

``report`` builds non-overlapping bar-close decisions from the broker candle
corpus, applies the same rule gate the runtime uses, and prints the numbers the
validation gate needs. It never claims an edge and never calls bar-close
settlement a tick observation.
"""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, List, Optional, Sequence

from engines.data.candles import CANDLE_SECONDS, CandleSnapshot
from engines.signal.cycle_driven.calibration import CycleDrivenCalibration
from engines.signal.cycle_driven.dataset_bar import BarDataset, build_bar_samples
from settings import load_settings

from tools.history_data.storage import candles_path

DEFAULT_SIZE = 60
DEFAULT_PAYOUT = 0.85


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


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="tools signal")
    sub = parser.add_subparsers(dest="command")
    report = sub.add_parser("report", help="Bars-only cycle rule report")
    report.add_argument("--asset", default="BCHUSD-OTC")
    report.add_argument("--size", type=int, default=DEFAULT_SIZE)
    report.add_argument("--payout", type=float, default=DEFAULT_PAYOUT)
    report.add_argument("--settings", default="settings.json")
    report.add_argument("--limit-segments", type=int, default=None)
    report.add_argument("--json", action="store_true")

    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command != "report":
        parser.print_help()
        return 2
    settings = load_settings(args.settings, repo_root=Path.cwd())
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


if __name__ == "__main__":
    raise SystemExit(main())
